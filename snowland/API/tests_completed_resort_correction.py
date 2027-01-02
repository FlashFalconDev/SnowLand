import uuid
from datetime import time, timedelta

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Control.models import UserProfile
from Coach.models import Coach, CoachPayRule, PayrollStatement
from Coach.payroll import calculate_payroll_statement
from Coach.payroll_supplements import available_supplement_bookings, supplement_amounts, verify_course_supplement
from Coursekit.models import CourseCategory, CourseType
from Resorts.models import Campus, EquipmentAssistanceTimeSlot, OperatingPolicy, PaymentAccount, Resorts
from booking.models import Booking, Payment, Reservation, ReservationGroup


class CompletedResortCorrectionTests(TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        other_tenant = Client.objects.create(name='Other', internal_code='other')
        self.resort_a = Resorts.objects.create(client=self.tenant, name='a', display_name='A 雪場')
        self.resort_a2 = Resorts.objects.create(client=self.tenant, name='a2', display_name='A2 雪場')
        self.resort_b = Resorts.objects.create(client=self.tenant, name='b', display_name='B 雪場')
        self.foreign_resort = Resorts.objects.create(client=other_tenant, name='x', display_name='外部雪場')
        self.campus = Campus.objects.create(client=self.tenant, name='A 校區', code='a')
        self.campus.resorts.add(self.resort_a, self.resort_a2)
        self.other_campus = Campus.objects.create(client=self.tenant, name='B 校區', code='b')
        self.other_campus.resorts.add(self.resort_b)
        OperatingPolicy.objects.create(client=self.tenant)
        self.superuser = User.objects.create_superuser('root', 'root@example.com', 'test-password')
        self.manager = self.make_manager('manager', ['orders'], self.campus)
        self.outsider = self.make_manager('outsider', ['evaluations'], self.campus)
        self.other_manager = self.make_manager('other-manager', ['orders'], self.other_campus)
        self.campus_viewer = self.make_manager('campus-viewer', ['orders'], self.campus, role='campus_manager')

        student = User.objects.create_user('student', 'student@example.test')
        coach = Coach.objects.create(client=self.tenant, name='教練 A')
        coach.campuses.add(self.campus)
        course_type = CourseType.objects.create(category=CourseCategory.objects.create(client=self.tenant, name='單板'), name='初階')
        self.group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=student, name='假資料訂單')
        day = timezone.localdate() - timedelta(days=2)
        self.done = self.make_reservation(course_type, coach, day, status='completed', fee=10000)
        self.pending = self.make_reservation(course_type, coach, day + timedelta(days=5), status='manually_assigned', fee=8000)
        self.payment = Payment.objects.create(reservation_group=self.group, user=student, status='paid', payment_method='bank_transfer')
        self.url = f'/api/admin/snowland/orders/{self.group.pk}/correct-course-resort/'

    def make_manager(self, username, permissions, campus, role=''):
        user = User.objects.create_user(username, f'{username}@example.test', 'test-password')
        profile = UserProfile.objects.get(user=user)
        profile.is_manager = True
        profile.manager_client = self.tenant
        profile.role = role
        profile.admin_permissions = permissions
        profile.save()
        profile.campuses.add(campus)
        user.refresh_from_db()
        return user

    def make_reservation(self, course_type, coach, day, *, status, fee):
        reservation = Reservation.objects.create(
            group=self.group, resort=self.resort_a, course_type=course_type, preferred_coach=coach,
            status=status, number_of_people=2, course_fee=fee,
        )
        Booking.objects.create(
            reservation=reservation, course_type='單板', course_name='初階', date=day,
            start_time=time(9), end_time=time(11), is_scheduled=True,
        )
        return reservation

    def api(self, user):
        api = APIClient()
        api.force_authenticate(user)
        return api

    def post(self, user, **overrides):
        payload = {'reservation_id': self.done.pk, 'resort_id': self.resort_a2.pk, 'reason': '實際在 A2 上課'}
        payload.update(overrides)
        return self.api(user).post(self.url, payload, format='json')

    def assert_unchanged(self):
        self.done.refresh_from_db()
        self.assertEqual(self.done.resort_id, self.resort_a.pk)
        self.assertEqual(self.group.revisions.count(), 0)

    def test_correction_changes_only_resort_and_records_revision(self):
        before = {
            'done': Reservation.objects.filter(pk=self.done.pk).values().get(),
            'pending': Reservation.objects.filter(pk=self.pending.pk).values().get(),
            'payment': Payment.objects.filter(pk=self.payment.pk).values().get(),
            'bookings': list(Booking.objects.filter(reservation=self.done).values()),
        }
        response = self.post(self.superuser)
        self.assertEqual(response.status_code, 200, response.data)

        expected_done = dict(before['done'], resort_id=self.resort_a2.pk, billing_resort_id=self.resort_a.pk, billing_resort_fixed=True)
        self.assertEqual(Reservation.objects.filter(pk=self.done.pk).values().get(), expected_done)
        self.assertEqual(Reservation.objects.filter(pk=self.pending.pk).values().get(), before['pending'])
        self.assertEqual(Payment.objects.filter(pk=self.payment.pk).values().get(), before['payment'])
        self.assertEqual(list(Booking.objects.filter(reservation=self.done).values()), before['bookings'])
        self.assertEqual(self.done.__class__.objects.get(pk=self.done.pk).status, 'completed')

        revision = self.group.revisions.get()
        self.assertEqual(revision.created_by_id, self.superuser.pk)
        self.assertIn('A 雪場 → A2 雪場', revision.reason)
        self.assertIn('實際在 A2 上課', revision.reason)
        self.assertEqual(revision.difference_amount, 0)
        self.assertEqual(revision.snapshot['resort_correction']['from_resort_id'], self.resort_a.pk)
        self.assertEqual(revision.snapshot['resort_correction']['to_resort_id'], self.resort_a2.pk)

    def test_campus_manager_with_order_edit_can_correct_and_repeat_is_rejected(self):
        self.assertEqual(self.post(self.manager).status_code, 200)
        self.done.refresh_from_db()
        self.assertEqual(self.done.resort_id, self.resort_a2.pk)
        again = self.post(self.manager)
        self.assertEqual(again.status_code, 400)
        self.assertEqual(self.group.revisions.count(), 1)

    def test_user_without_order_edit_permission_cannot_correct_or_list(self):
        self.assertEqual(self.post(self.outsider).status_code, 403)
        self.assertEqual(
            self.api(self.outsider).get(self.url, {'reservation_id': self.done.pk}).status_code, 403,
        )
        self.assert_unchanged()

    def test_campus_summary_viewer_cannot_correct(self):
        self.assertEqual(self.post(self.campus_viewer).status_code, 403)
        self.assert_unchanged()

    def test_manager_of_another_campus_cannot_correct(self):
        self.assertIn(self.post(self.other_manager).status_code, (403, 404))
        self.assert_unchanged()
        self.assertIn(self.post(self.other_manager, resort_id=self.resort_b.pk).status_code, (403, 404))
        self.assert_unchanged()

    def test_unfinished_group_is_rejected(self):
        response = self.post(self.superuser, reservation_id=self.pending.pk)
        self.assertEqual(response.status_code, 400)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.resort_id, self.resort_a.pk)
        self.assertEqual(self.group.revisions.count(), 0)

    def test_invalid_targets_and_missing_reason_are_rejected(self):
        for overrides in (
            {'resort_id': self.resort_a.pk},
            {'resort_id': self.foreign_resort.pk},
            {'resort_id': 'abc'},
            {'resort_id': None},
            {'reason': '  '},
            {'reason': 'x' * 201},
            {'reservation_id': 0},
        ):
            with self.subTest(overrides=overrides):
                response = self.post(self.superuser, **overrides)
                self.assertIn(response.status_code, (400, 404), response.data)
        self.assert_unchanged()

    def test_options_list_only_other_resorts_of_the_order_campus(self):
        response = self.api(self.manager).get(self.url, {'reservation_id': self.done.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['resorts'], [{'id': self.resort_a2.pk, 'name': 'A2 雪場', 'campus_names': ['A 校區']}])

    def test_response_carries_updated_resort_so_the_screen_needs_no_reload(self):
        response = self.post(self.superuser)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data'], {
            'reservation_id': self.done.pk, 'resort': {'id': self.resort_a2.pk, 'name': 'A2 雪場'},
        })

    def test_head_and_other_methods_never_reach_the_write_branch(self):
        api = self.api(self.superuser)
        payload = {'reservation_id': self.done.pk, 'resort_id': self.resort_a2.pk, 'reason': 'x'}
        self.assertEqual(api.head(self.url, payload).status_code, 200)
        for method in ('put', 'patch', 'delete'):
            with self.subTest(method=method):
                self.assertEqual(getattr(api, method)(self.url, payload, format='json').status_code, 405)
        self.assert_unchanged()

    def test_post_requires_csrf_token_and_accepts_the_cookie_header_pair(self):
        api = APIClient(enforce_csrf_checks=True)
        api.force_login(self.superuser)
        payload = {'reservation_id': self.done.pk, 'resort_id': self.resort_a2.pk, 'reason': '實際在 A2 上課'}
        self.assertEqual(api.post(self.url, payload, format='json').status_code, 403)
        self.assert_unchanged()
        # The option list (GET) issues the cookie the admin frontend then echoes in X-CSRFToken.
        self.assertEqual(api.get(self.url, {'reservation_id': self.done.pk}).status_code, 200)
        token = api.cookies['csrftoken'].value
        response = api.post(self.url, payload, format='json', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200, response.data)

    def test_revision_shows_no_amount_difference_even_when_totals_drifted(self):
        from booking.operations import record_order_revision
        record_order_revision(self.group, user=self.superuser, change_type='create')
        Reservation.objects.filter(pk=self.done.pk).update(payment_amount=12345)
        self.assertEqual(self.post(self.superuser).status_code, 200)
        self.assertEqual(self.group.revisions.order_by('-version').first().difference_amount, 0)


class CrossCampusResortCorrectionTests(CompletedResortCorrectionTests):
    """Cross-campus correction records only the real resort; campus, money and the paying account stay."""

    def setUp(self):
        super().setUp()
        self.student = self.group.user
        self.both = self.make_manager('both', ['orders'], self.campus)
        UserProfile.objects.get(user=self.both).campuses.add(self.other_campus)
        self.account_a = self.make_account('帳戶 A', '111', self.resort_a)
        self.account_b = self.make_account('帳戶 B', '222', self.resort_b)
        self.account_c = self.make_account('帳戶 C', '333', self.resort_a2)

    def make_account(self, name, number, resort):
        account = PaymentAccount.objects.create(
            client=self.tenant, name=name, bank_name='銀行', bank_branch='分行', account_number=number, account_holder='戶名',
        )
        if resort is not None:
            account.resorts.add(resort)
        return account

    def shown_account(self, group=None):
        group = group or self.group
        response = self.api(group.user).get('/booking/snowland/api/payment-info/', {'reservation_group': group.pk})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['bank_info']['bank_account_number']

    def test_operator_with_both_campuses_can_record_other_campus_resort_and_nothing_else_moves(self):
        group_before = ReservationGroup.objects.filter(pk=self.group.pk).values().get()
        pending_before = Reservation.objects.filter(pk=self.pending.pk).values().get()
        response = self.post(self.both, resort_id=self.resort_b.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.done.refresh_from_db()
        self.assertEqual(self.done.resort_id, self.resort_b.pk)
        self.assertEqual(ReservationGroup.objects.filter(pk=self.group.pk).values().get(), group_before)
        self.assertEqual(Reservation.objects.filter(pk=self.pending.pk).values().get(), pending_before)
        self.assertEqual(self.group.revisions.get().difference_amount, 0)

    def test_superuser_can_cross_campus_but_one_campus_operator_cannot(self):
        self.assertEqual(self.post(self.manager, resort_id=self.resort_b.pk).status_code, 400)
        self.assert_unchanged()
        self.assertEqual(self.post(self.superuser, resort_id=self.resort_b.pk).status_code, 200)

    def test_options_include_other_campus_only_when_operator_manages_it_and_all_its_campuses(self):
        names = lambda user: [row['name'] for row in self.api(user).get(
            self.url, {'reservation_id': self.done.pk}).data['data']['resorts']]
        self.assertEqual(names(self.manager), ['A2 雪場'])
        self.assertEqual(sorted(names(self.both)), ['A2 雪場', 'B 雪場'])
        third = Campus.objects.create(client=self.tenant, name='C 校區', code='c')
        third.resorts.add(self.resort_b)  # B resort now also belongs to a campus the operator cannot manage
        self.assertEqual(names(self.both), ['A2 雪場'])
        self.assertEqual(self.post(self.both, resort_id=self.resort_b.pk).status_code, 400)

    def test_resort_shared_with_a_campus_the_operator_cannot_manage_is_hidden_and_refused(self):
        third = Campus.objects.create(client=self.tenant, name='C 校區', code='c')
        third.resorts.add(self.resort_a2)  # A2 belongs to the order's campus A *and* to C, which `manager` cannot manage
        listed = self.api(self.manager).get(self.url, {'reservation_id': self.done.pk})
        self.assertEqual(listed.data['data']['resorts'], [])
        self.assertNotIn('C 校區', str(listed.data))
        self.assertEqual(self.post(self.manager).status_code, 400)
        self.assert_unchanged()
        self.assertEqual(self.group.revisions.count(), 0)
        # an operator of both A and C can use it; a superuser always can
        both_ac = self.make_manager('both-ac', ['orders'], self.campus)
        UserProfile.objects.get(user=both_ac).campuses.add(third)
        self.assertEqual(self.post(both_ac).status_code, 200)

    def test_operator_not_managing_the_orders_own_campus_gets_no_options(self):
        listed = self.api(self.other_manager).get(self.url, {'reservation_id': self.done.pk})
        self.assertIn(listed.status_code, (200, 404))
        if listed.status_code == 200:
            self.assertEqual(listed.data['data']['resorts'], [])

    def test_selected_campus_header_does_not_widen_or_narrow_permission_checks(self):
        api = self.api(self.both)
        response = api.post(self.url, {'reservation_id': self.done.pk, 'resort_id': self.resort_b.pk, 'reason': '跨校區'},
                            format='json', HTTP_X_CAMPUS_ID=str(self.campus.pk))
        self.assertEqual(response.status_code, 200, response.data)

    def make_foreign_order(self, code='JPY', *, bank_number='111'):
        """Foreign order: stored snapshot account (disabled later by tests) plus a resort-matched account."""
        stored = self.make_account(f'{code} 舊', bank_number, self.resort_a)
        PaymentAccount.objects.filter(pk=stored.pk).update(currency=code)
        self.group.currency_snapshot = {
            'currency': code, 'base_currency': 'TWD', 'rate': '4.00000000', 'base_amount': 1000, 'amount': 4000,
            'bank_info': {'account_id': stored.pk, 'bank_name': '銀行', 'bank_branch': '分行',
                          'bank_account_number': bank_number, 'bank_account_holder': '戶名'}}
        self.group.save(update_fields=['currency_snapshot'])
        self.payment.payment_account = None
        self.payment.status = 'unpaid'
        self.payment.save(update_fields=['payment_account', 'status'])
        return stored

    def swap_for_same_data_account(self, stored, code):
        replacement = self.make_account(f'{code} 新', stored.account_number, self.resort_a)
        PaymentAccount.objects.filter(pk=replacement.pk).update(currency=code)
        PaymentAccount.objects.filter(pk=stored.pk).update(is_active=False)
        return replacement

    def test_foreign_currency_orders_cannot_be_corrected(self):
        from booking.currency import PAYMENT_CURRENCY_CODES
        from booking.models import OrderRevision
        for code in PAYMENT_CURRENCY_CODES[1:]:
            with self.subTest(currency=code):
                self.make_foreign_order(code)
                revisions = OrderRevision.objects.filter(group=self.group).count()
                response = self.post(self.both, resort_id=self.resort_b.pk)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('外幣', response.data['msg'])
                self.assertIn('不支援', response.data['msg'])
                self.done.refresh_from_db()
                self.assertEqual(self.done.resort_id, self.resort_a.pk)
                self.assertFalse(self.done.billing_resort_fixed)
                self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), revisions)

    def test_foreign_order_options_explain_why_nothing_can_be_picked(self):
        self.make_foreign_order('JPY')
        listed = self.api(self.both).get(self.url, {'reservation_id': self.done.pk})
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data['data']['resorts'], [])
        self.assertIn('外幣', listed.data['data']['blocked_reason'])
        self.group.currency_snapshot = {}
        self.group.save(update_fields=['currency_snapshot'])
        Payment.objects.filter(pk=self.payment.pk).update(status='paid')
        listed = self.api(self.both).get(self.url, {'reservation_id': self.done.pk})
        self.assertNotIn('blocked_reason', listed.data['data'])
        self.assertTrue(listed.data['data']['resorts'])

    def test_foreign_order_disabled_account_replaced_by_same_data_account_can_still_be_amended(self):
        from API.order_amendment_resorts import payment_resort_review
        stored = self.make_foreign_order('JPY')
        self.swap_for_same_data_account(stored, 'JPY')
        self.assertTrue(payment_resort_review(self.group, [self.resort_a.pk]))

    def test_foreign_order_payment_record_behaves_as_before_when_snapshot_account_is_gone(self):
        from booking.operations import resolve_payment_account, sync_group_payment_window
        stored = self.make_foreign_order('JPY')
        replacement = self.swap_for_same_data_account(stored, 'JPY')
        self.assertEqual(resolve_payment_account(self.group).pk, replacement.pk)
        self.payment.delete()
        self.assertEqual(sync_group_payment_window(self.group).payment_account_id, replacement.pk)
        stored.delete()
        Payment.all_objects.filter(reservation_group=self.group).delete()
        self.assertEqual(sync_group_payment_window(self.group).payment_account_id, replacement.pk)

    def test_foreign_order_account_choice_ignores_the_snapshot_account_like_before(self):
        from booking.operations import resolve_payment_account
        self.make_foreign_order('JPY')
        other = self.make_account('日幣 C', '333', self.resort_a2)
        PaymentAccount.objects.filter(pk=other.pk).update(currency='JPY')
        Reservation.objects.filter(group=self.group).update(resort=self.resort_a2)
        self.assertEqual(resolve_payment_account(self.group).account_number, '333')

    # ---- 只允許「已付清、無待收款」的台幣單 ----
    SETTLE_MSG = '請先收完款再更正'

    def assert_blocked(self):
        from booking.models import OrderRevision
        revisions = OrderRevision.objects.filter(group=self.group).count()
        response = self.post(self.both, resort_id=self.resort_b.pk)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn(self.SETTLE_MSG, response.data['msg'])
        self.done.refresh_from_db()
        self.assertEqual(self.done.resort_id, self.resort_a.pk)
        self.assertFalse(self.done.billing_resort_fixed)
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), revisions)
        listed = self.api(self.both).get(self.url, {'reservation_id': self.done.pk})
        self.assertEqual(listed.data['data']['resorts'], [])
        self.assertIn(self.SETTLE_MSG, listed.data['data']['blocked_reason'])

    def test_unpaid_or_unconfirmed_payment_is_blocked(self):
        for status in ('unpaid', 'pending', 'expired', 'refunded'):
            with self.subTest(status=status):
                Payment.objects.filter(pk=self.payment.pk).update(status=status)
                self.assert_blocked()

    def test_order_without_any_payment_is_blocked(self):
        Payment.all_objects.filter(reservation_group=self.group).delete()
        self.assert_blocked()

    def test_latest_payment_decides_not_an_older_paid_one(self):
        Payment.objects.create(reservation_group=self.group, user=self.student, status='unpaid', payment_method='bank_transfer')
        self.assert_blocked()

    def test_every_outstanding_amendment_state_is_blocked_but_settled_ones_are_not(self):
        from booking.models import OrderAmendment, OrderRevision
        for status in ('topup_due', 'topup_reported', 'refund_account_due', 'refund_due'):
            with self.subTest(status=status):
                revision = OrderRevision.objects.create(group=self.group, version=900 + len(status), reason='改單', snapshot={})
                row = OrderAmendment.objects.create(group=self.group, revision=revision, previous_total=1, new_total=2,
                                                    difference_amount=1000, balance_amount=1000 if 'topup' in status else -1000, status=status,
                                                    request_key=uuid.uuid4(), request_fingerprint='x', reason='改單')
                self.assert_blocked()
                row.delete()
        for status in ('included_in_order', 'no_difference', 'settled', 'superseded', 'cancelled'):
            with self.subTest(status=status):
                revision = OrderRevision.objects.create(group=self.group, version=800 + len(status), reason='改單', snapshot={})
                row = OrderAmendment.objects.create(group=self.group, revision=revision, previous_total=1, new_total=1,
                                                    difference_amount=0, balance_amount=0, status=status,
                                                    request_key=uuid.uuid4(), request_fingerprint='x', reason='改單')
                listed = self.api(self.both).get(self.url, {'reservation_id': self.done.pk})
                self.assertNotIn('blocked_reason', listed.data['data'])
                row.delete()

    def test_pending_cancellation_refund_is_blocked(self):
        from booking.models import CancellationRequest
        for status in ('requested', 'approved'):
            with self.subTest(status=status):
                request = CancellationRequest.objects.create(group=self.group, status=status, reason='other')
                self.assert_blocked()
                request.delete()

    def test_paid_order_with_nothing_outstanding_is_still_corrected(self):
        response = self.post(self.both, resort_id=self.resort_b.pk)
        self.assertEqual(response.status_code, 200, response.data)

    def test_status_is_rechecked_under_the_lock_not_only_in_the_menu(self):
        # the menu was opened while paid; the payment is reversed before the POST arrives
        listed = self.api(self.both).get(self.url, {'reservation_id': self.done.pk})
        self.assertNotIn('blocked_reason', listed.data['data'])
        Payment.objects.filter(pk=self.payment.pk).update(status='refunded')
        self.assert_blocked()

    # ---- 收款帳戶：不另外凍結，和 origin/bot 一樣 ----
    def test_correction_never_touches_payments_or_accounts(self):
        Payment.objects.filter(pk=self.payment.pk).update(payment_account=self.account_a)
        before = list(Payment.all_objects.filter(reservation_group=self.group).values('pk', 'status', 'payment_account_id', 'DataJSON'))
        self.assertEqual(self.post(self.both, resort_id=self.resort_b.pk).status_code, 200)
        self.assertEqual(list(Payment.all_objects.filter(reservation_group=self.group).values('pk', 'status', 'payment_account_id', 'DataJSON')), before)
        self.assertFalse(hasattr(self.group, 'frozen_payment_account'))

    def test_no_freeze_marker_is_written_into_the_revision(self):
        from booking.models import OrderRevision
        self.assertEqual(self.post(self.both, resort_id=self.resort_b.pk).status_code, 200)
        snapshot = OrderRevision.objects.filter(group=self.group).latest('version').snapshot
        self.assertNotIn('payment_account_id', snapshot['resort_correction'])

    def test_old_revision_with_correction_reason_prefix_does_not_freeze_anything(self):
        # review round 7 case 2: a revision whose reason merely starts with the old prefix must not pin the account
        from booking.models import OrderRevision
        from booking.operations import resolve_payment_account
        OrderRevision.objects.create(group=self.group, version=1, reason='更正實際授課雪場：舊紀錄', snapshot={'resort_correction': {'payment_account_id': self.account_b.pk}})
        self.assertEqual(resolve_payment_account(self.group).pk, self.account_a.pk)
        Reservation.objects.filter(group=self.group).update(resort=self.resort_b)
        self.assertEqual(resolve_payment_account(self.group).pk, self.account_b.pk)

    def test_account_lookup_after_correction_uses_the_billing_resort_not_the_actual_one(self):
        from booking.operations import resolve_payment_account, sync_group_payment_window
        self.pending.delete()
        self.assertEqual(self.post(self.both, resort_id=self.resort_b.pk).status_code, 200)
        self.assertEqual(resolve_payment_account(self.group).pk, self.account_a.pk)
        self.assertEqual(self.shown_account(), '111')
        self.payment.delete()
        self.assertEqual(sync_group_payment_window(self.group).payment_account_id, self.account_a.pk)

    def test_resolve_payment_account_has_no_correction_special_case(self):
        import inspect
        from booking import operations
        source = inspect.getsource(operations.resolve_payment_account)
        self.assertNotIn('correction', source)
        self.assertNotIn('frozen', source)
        self.assertFalse(hasattr(operations, 'correction_payment_account'))

    def test_later_topup_account_is_the_billing_resorts_and_only_that_account_is_needed(self):
        """Corrected order: later top-up accounts come from the billing (original) resort; the actual resort's account is irrelevant."""
        from API.order_amendment_resorts import payment_resort_review
        from booking.operations import account_resort_ids, resolve_payment_account
        self.pending.delete()
        PaymentAccount.objects.exclude(pk=self.account_a.pk).delete()  # only the original resort has an account
        Payment.objects.filter(pk=self.payment.pk).update(payment_account=self.account_a)
        self.assertEqual(self.post(self.both, resort_id=self.resort_b.pk).status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.payment_account_id, self.account_a.pk)
        self.assertEqual(resolve_payment_account(self.group).pk, self.account_a.pk)
        rows = list(self.group.reservations.live())
        # an amendment moving the lesson to the third resort still resolves the original resort's account
        self.assertEqual(
            resolve_payment_account(self.group, resort_ids=account_resort_ids(rows, {self.done.pk: self.resort_a2.pk})).pk,
            self.account_a.pk)
        self.assertFalse(payment_resort_review(self.group, [self.resort_a2.pk]))

    def test_reports_stay_inside_the_orders_campus(self):
        from API.coach_workload import workload_resorts
        self.assertEqual(self.post(self.both, resort_id=self.resort_b.pk).status_code, 200)
        self.done.refresh_from_db()
        self.assertEqual(self.done.group.campus_id, self.campus.pk)
        self.assertIn(self.resort_b.pk, workload_resorts(self.tenant, [self.campus.pk]).values_list('pk', flat=True))
        # a campus-B-only operator still cannot see campus A's order
        self.assertEqual(self.api(self.other_manager).get(f'/api/admin/snowland/orders/{self.group.pk}/').status_code, 404)


class BillingResortTests(CrossCampusResortCorrectionTests):
    """Revenue by resort keeps following the resort the order was sold for."""

    def revenue(self, resort):
        day = (timezone.localdate() + timedelta(days=10)).isoformat()
        start = (timezone.localdate() - timedelta(days=30)).isoformat()
        params = {'period': 'custom', 'start_date': start, 'end_date': day, 'date_basis': 'completed'}
        if resort:
            params['resort_id'] = resort.pk
        response = self.api(self.superuser).get('/api/admin/snowland/dashboard/', params, HTTP_X_CAMPUS_ID='all')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def complete_all(self):
        self.pending.status = 'completed'
        self.pending.save(update_fields=['status'], recalculate_fees=False)
        self.payment.status = 'paid'
        self.payment.save(update_fields=['status'])

    def test_first_correction_writes_original_resort_and_later_ones_keep_it(self):
        self.assertEqual(self.post(self.superuser).status_code, 200)
        self.done.refresh_from_db()
        self.assertEqual((self.done.resort_id, self.done.billing_resort_id), (self.resort_a2.pk, self.resort_a.pk))
        self.assertEqual(self.post(self.both, resort_id=self.resort_b.pk).status_code, 200)
        self.done.refresh_from_db()
        self.assertEqual((self.done.resort_id, self.done.billing_resort_id), (self.resort_b.pk, self.resort_a.pk))

    def test_revenue_filter_stays_on_original_resort_after_correction(self):
        self.complete_all()
        self.assertEqual(self.revenue(self.resort_a)['stats']['revenue'], 18000)
        self.assertEqual(self.post(self.superuser).status_code, 200)
        self.assertEqual(self.revenue(self.resort_a)['stats']['revenue'], 18000)
        self.assertEqual(self.revenue(self.resort_a2)['stats']['revenue'], 0)
        self.assertEqual(self.revenue(None)['stats']['revenue'], 18000)


    def test_correcting_completed_resort_preserves_revenue_and_original_payroll_for_supplement(self):
        self.complete_all()
        booking = self.done.bookings.get()
        coach = self.done.preferred_coach
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA original equipment',
                                                           day_type='previous_day')
        Reservation.objects.filter(pk=self.done.pk).update(
            equipment_assistance_time_slot=slot, is_preferred_coach=True, coach_fee=500,
        )
        CoachPayRule.objects.create(coach=coach, discipline='snowboard', hourly_rate=1000,
                                    specified_fee=500, assistance_hour_factor='0.5')
        CoachPayRule.objects.create(coach=coach, discipline='snowboard', effective_from=booking.date,
                                    certification_level='lesson-day', hourly_rate=1600, specified_fee=500,
                                    assistance_hour_factor='0.5')
        payroll_args = {'coach': coach, 'campus': self.campus, 'period_start': booking.date, 'period_end': booking.date}
        original_revenue = self.revenue(self.resort_a)['stats']['revenue']
        self.assertGreater(original_revenue, 0)
        with transaction.atomic():
            original = calculate_payroll_statement(**payroll_args)
            original_amounts = (original.course_pay, original.specified_fees, original.assistance_pay)
            transaction.set_rollback(True)
        self.assertEqual(original_amounts, (3200, 500, 500))

        corrected = self.post(self.superuser)
        self.assertEqual(corrected.status_code, 200, corrected.data)
        self.done.refresh_from_db()
        self.assertEqual((self.done.resort_id, self.done.billing_resort_id, self.done.equipment_assistance_time_slot_id),
                         (self.resort_a2.pk, self.resort_a.pk, slot.pk))
        self.assertEqual(self.revenue(self.resort_a)['stats']['revenue'], original_revenue)
        self.assertEqual(self.revenue(self.resort_a2)['stats']['revenue'], 0)

        locked = PayrollStatement.objects.create(**payroll_args, status='paid')
        preview = supplement_amounts(locked, available_supplement_bookings(locked))[booking.pk]
        options = {item['kind']: item for item in preview['award_options']}
        self.assertEqual((preview['hourly_amount'], options['specified']['amount'], options['assistance']['amount']),
                         original_amounts)
        recorded, created = verify_course_supplement(source_statement=locked, booking_id=booking.pk,
            amount=4200, note='QA checked', actor=self.superuser, award_keys=[item['key'] for item in options.values()])
        self.assertTrue(created)
        self.assertEqual(recorded.amount, 4200)
        self.assertEqual([item['amount'] for item in recorded.included_awards], [500, 500])
        self.assertEqual(self.revenue(self.resort_a)['stats']['revenue'], original_revenue)

    def test_uncorrected_orders_and_django_admin_edits_fall_back_to_resort(self):
        self.complete_all()
        self.pending.resort = self.resort_a2
        self.pending.save(update_fields=['resort'], recalculate_fees=False)
        self.assertIsNone(self.pending.billing_resort_id)
        self.assertEqual(self.revenue(self.resort_a2)['stats']['revenue'], 8000)
        self.assertEqual(self.revenue(self.resort_a)['stats']['revenue'], 10000)

    def test_order_without_resort_stays_outside_every_resort_after_correction(self):
        self.complete_all()
        Reservation.objects.filter(pk=self.done.pk).update(resort=None)
        self.assertEqual(self.revenue(self.resort_a2)['stats']['revenue'], 0)
        self.assertEqual(self.post(self.superuser).status_code, 200)
        self.done.refresh_from_db()
        self.assertEqual(self.done.resort_id, self.resort_a2.pk)
        self.assertIsNone(self.done.billing_resort_key)
        self.assertEqual(self.revenue(self.resort_a2)['stats']['revenue'], 0)
        self.assertEqual(self.post(self.superuser, resort_id=self.resort_a.pk, reason='再更正').status_code, 200)
        self.assertEqual(self.revenue(self.resort_a2)['stats']['revenue'], 0)
        self.assertEqual(self.revenue(self.resort_a)['stats']['revenue'], 8000)

    def test_django_admin_cannot_delete_a_resort_used_by_orders(self):
        self.assertEqual(self.post(self.superuser).status_code, 200)
        Reservation.objects.filter(pk=self.done.pk).update(resort=self.resort_a2)
        self.client.force_login(self.superuser)
        self.superuser.is_staff = True
        self.superuser.save(update_fields=['is_staff'])
        url = f'/admin/Resorts/resorts/{self.resort_a.pk}/delete/'
        self.client.post(url, {'post': 'yes'})
        self.assertTrue(Resorts.objects.filter(pk=self.resort_a.pk).exists())
        self.done.refresh_from_db()
        self.assertEqual(self.done.billing_resort_id, self.resort_a.pk)
        with self.assertRaises(ProtectedError), transaction.atomic():
            Resorts.objects.filter(pk=self.resort_a.pk).delete()
        with self.assertRaises(ProtectedError), transaction.atomic():
            self.resort_a.delete()

    def test_corrected_from_resort_is_still_offered_to_a_campus_scoped_viewer(self):
        self.complete_all()
        self.assertEqual(self.post(self.both, resort_id=self.resort_b.pk).status_code, 200)
        options = {item['id'] for item in self.revenue(None)['resort_options']}
        self.assertIn(self.resort_a.pk, options)

    def test_resort_with_only_billing_history_cannot_be_deleted(self):
        self.assertEqual(self.post(self.superuser).status_code, 200)
        Reservation.objects.filter(pk=self.done.pk).update(resort=self.resort_a2)
        response = self.api(self.superuser).delete(f'/api/admin/snowland/resorts/{self.resort_a.pk}/')
        self.assertEqual(response.status_code, 400, getattr(response, 'data', None))
        self.assertTrue(Resorts.objects.filter(pk=self.resort_a.pk).exists())

    def test_correction_keeps_revenue_on_original_resort_and_account_on_original_resort(self):
        from booking.operations import resolve_payment_account
        self.complete_all()
        self.pending.delete()
        self.assertEqual(self.post(self.both, resort_id=self.resort_b.pk).status_code, 200)
        self.assertEqual(self.revenue(self.resort_a)['stats']['revenue'], 10000)
        self.assertEqual(self.revenue(self.resort_b)['stats']['revenue'], 0)
        self.assertEqual(resolve_payment_account(self.group).pk, self.account_a.pk)

    def test_third_resort_move_after_correction_keeps_billing_on_the_first_resort(self):
        """Documented: A -> correct to B -> amend to A2. Actual resort follows the amendment (A2);
        billing resort (revenue + payment account) stays A. Amendments never rewrite it."""
        from booking.operations import account_resort_ids, resolve_payment_account
        self.complete_all()
        self.pending.delete()
        self.assertEqual(self.post(self.both, resort_id=self.resort_b.pk).status_code, 200)
        Reservation.objects.filter(pk=self.done.pk).update(resort=self.resort_a2)  # what an amendment writes
        self.done.refresh_from_db()
        self.assertEqual((self.done.resort_id, self.done.billing_resort_id, self.done.billing_resort_fixed),
                         (self.resort_a2.pk, self.resort_a.pk, True))
        self.assertEqual(self.revenue(self.resort_a)['stats']['revenue'], 10000)
        self.assertEqual(self.revenue(self.resort_a2)['stats']['revenue'], 0)
        self.assertEqual(resolve_payment_account(self.group).pk, self.account_a.pk)
        self.assertEqual(
            resolve_payment_account(self.group, resort_ids=account_resort_ids(
                self.group.reservations.live(), {self.done.pk: self.resort_b.pk})).pk,
            self.account_a.pk)

    def test_uncorrected_order_account_still_follows_the_current_resort(self):
        from booking.operations import resolve_payment_account
        Reservation.objects.filter(group=self.group).update(resort=self.resort_b)
        self.assertEqual(resolve_payment_account(self.group).pk, self.account_b.pk)

    def test_order_without_resort_corrected_gets_no_resort_account_match(self):
        from booking.operations import resolve_payment_account
        general = self.make_account('通用', '999', None)
        self.pending.delete()
        Reservation.objects.filter(pk=self.done.pk).update(resort=None)
        self.assertEqual(self.post(self.superuser).status_code, 200)
        self.assertEqual(resolve_payment_account(self.group).pk, general.pk)

    def test_uncorrected_unpaid_order_keeps_its_account_after_one_group_is_cancelled(self):
        """Same as origin/bot: a cancelled group of an uncorrected order still counts toward the account."""
        from booking.operations import resolve_payment_account
        Reservation.objects.filter(pk=self.pending.pk).update(resort=self.resort_b)
        self.payment.status = 'unpaid'
        self.payment.save(update_fields=['status'])
        self.assertEqual(resolve_payment_account(self.group).pk, self.account_a.pk)
        Reservation.objects.filter(pk=self.done.pk).update(status='cancelled')
        self.assertEqual(resolve_payment_account(self.group).pk, self.account_a.pk)
        self.assertEqual(self.shown_account(), self.account_a.account_number)

    def test_django_admin_shows_billing_resort_fields_read_only(self):
        from django.contrib import admin as django_admin
        from django.test import RequestFactory
        model_admin = django_admin.site._registry[Reservation]
        request = RequestFactory().get('/')
        request.user = self.superuser
        readonly = model_admin.get_readonly_fields(request, self.done)
        self.assertIn('billing_resort', readonly)
        self.assertIn('billing_resort_fixed', readonly)
