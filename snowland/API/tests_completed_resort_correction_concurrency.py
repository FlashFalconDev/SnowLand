import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import time as clock, timedelta
from unittest import mock
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import connection, connections
from django.db.utils import OperationalError
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from API import order_amendment_commit
from API import tests_completed_resort_correction as correction_fixtures
from API import tests_order_amendment_resorts as amendment_fixtures
from Client.models import Client
from Resorts.models import Campus, OperatingPolicy, Resorts
from booking.models import Booking, Payment, Reservation, ReservationGroup
from booking.operations import correct_completed_resort


@skipUnlessDBFeature('has_select_for_update')
class CompletedResortCorrectionConcurrencyTests(TransactionTestCase):
    """Two orders swapping resorts at once must both succeed (no 1213 deadlock, no retry)."""

    def test_concurrent_swap_between_two_orders_does_not_deadlock(self):
        if connection.vendor != 'mysql':
            self.skipTest('needs MySQL row locks')
        tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        OperatingPolicy.objects.create(client=tenant)
        resort_a = Resorts.objects.create(client=tenant, name='a', display_name='A 雪場')
        resort_b = Resorts.objects.create(client=tenant, name='b', display_name='B 雪場')
        campus = Campus.objects.create(client=tenant, name='校區', code='c')
        campus.resorts.add(resort_a, resort_b)
        actor = User.objects.create_superuser('root', 'root@example.com', 'test-password')
        student = User.objects.create_user('student', 'student@example.test')
        day = timezone.localdate() - timedelta(days=2)
        rows = []
        for resort in (resort_a, resort_b):
            group = ReservationGroup.objects.create(client=tenant, campus=campus, user=student, name=f'訂單{resort.pk}')
            Payment.objects.create(reservation_group=group, user=student, status='paid', payment_method='bank_transfer')  # only paid orders can be corrected
            reservation = Reservation.objects.create(group=group, resort=resort, status='completed', number_of_people=1, course_fee=100)
            rows.append((group, reservation, resort_b if resort == resort_a else resort_a))

        for _ in range(8):
            barrier = threading.Barrier(2)
            errors = []

            def swap(group, reservation, target):
                try:
                    barrier.wait(timeout=10)
                    correct_completed_resort(group.pk, reservation.pk, target.pk, tenant=tenant, actor=actor, reason='互換',
                                            accessible_campus_ids={campus.pk})
                except Exception as exc:  # noqa: BLE001 - report any failure, including OperationalError 1213
                    errors.append(repr(exc))
                finally:
                    connections.close_all()

            threads = [threading.Thread(target=swap, args=row) for row in rows]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            self.assertEqual(errors, [])
            # Next round swaps them back: each order now sits at the other's former target.
            rows = [
                (rows[0][0], rows[0][1], rows[1][2]),
                (rows[1][0], rows[1][1], rows[0][2]),
            ]


@skipUnlessDBFeature('has_select_for_update')
class CompletedResortCorrectionDuplicateRequestTests(TransactionTestCase):
    setUp = correction_fixtures.CompletedResortCorrectionTests.setUp
    make_manager = correction_fixtures.CompletedResortCorrectionTests.make_manager
    make_reservation = correction_fixtures.CompletedResortCorrectionTests.make_reservation
    api = correction_fixtures.CompletedResortCorrectionTests.api
    post = correction_fixtures.CompletedResortCorrectionTests.post

    def test_simultaneous_same_resort_corrections_record_one_revision(self):
        if connection.vendor != 'mysql':
            self.skipTest('needs MySQL row locks')
        before_payment = self.group.payments.values().get()
        ready = threading.Barrier(2)

        def correct():
            try:
                ready.wait(timeout=10)
                reply = self.post(self.superuser)
                return reply.status_code, reply.data['msg']
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(correct) for _ in range(2)]
            replies = [request.result(timeout=20) for request in requests]

        self.assertCountEqual([status for status, _ in replies], [200, 400], replies)
        self.assertIn('與目前不同的雪場', next(message for status, message in replies if status == 400))
        self.done.refresh_from_db()
        self.assertEqual(self.done.resort_id, self.resort_a2.pk)
        self.assertEqual(self.done.billing_resort_key, self.resort_a.pk)
        self.assertEqual(self.group.revisions.get().difference_amount, 0)
        self.assertEqual(self.group.payments.values().get(), before_payment)
        print(f'[release MySQL] {self.id()} assertions passed')


@skipUnlessDBFeature('has_select_for_update')
class CompletedResortCorrectionVersusAmendmentTests(TransactionTestCase):
    """Reviewer's case: a correction and a normal amendment on the SAME order must queue, not deadlock (1213)."""

    setUp = amendment_fixtures.OrderAmendmentResortTests.setUp
    draft = amendment_fixtures.OrderAmendmentResortTests.draft
    preview = amendment_fixtures.OrderAmendmentResortTests.preview
    confirm = amendment_fixtures.OrderAmendmentResortTests.confirm
    coach = amendment_fixtures.OrderAmendmentResortTests.coach

    def test_correction_and_amendment_on_one_order_do_not_deadlock(self):
        if connection.vendor != 'mysql':
            self.skipTest('needs MySQL row locks')
        # a second, already completed lesson group of the same order is what the correction fixes
        done = Reservation.objects.create(
            group=self.group, resort=self.resort_a, course_type=self.template.course_type,
            status='completed', number_of_people=1, course_fee=100,
        )
        Booking.objects.create(
            reservation=done, date=self.day - timedelta(days=30), start_time=clock(9), end_time=clock(12), is_scheduled=True,
        )
        # an ordinary time-only amendment of the other lesson group; it never changes a resort
        draft = amendment_fixtures.fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1, equipment=None)
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')
        quote = self.preview(draft)
        actor = self.superuser

        amend_holds_locks, correction_started = threading.Event(), threading.Event()
        real_hook = order_amendment_commit.active_refunds
        outcome = {}

        def pause_right_after_the_order_row_is_locked(*args, **kwargs):
            # first statement after the amendment locked the order row, before it locks the lessons
            amend_holds_locks.set()
            correction_started.wait(10)
            time.sleep(1.0)  # let the correction run into the amendment's locks
            return real_hook(*args, **kwargs)

        def amend():
            try:
                api = APIClient()
                api.force_authenticate(actor)
                outcome['amend'] = api.post(self.url_confirm, {
                    **draft, 'quote_token': quote['quote_token'], 'request_key': str(uuid4()),
                    'reason': 'QA 更換上課地點', 'confirmed': True,                 }, format='json').status_code
            except Exception as exc:  # noqa: BLE001
                outcome['amend'] = repr(exc)
            finally:
                connections.close_all()

        def correct():
            try:
                amend_holds_locks.wait(10)
                correction_started.set()
                correct_completed_resort(self.group.pk, done.pk, self.target.pk, tenant=self.tenant, actor=actor, reason='更正')
                outcome['correct'] = 'ok'
            except OperationalError as exc:
                outcome['correct'] = repr(exc)
            except Exception as exc:  # noqa: BLE001 - a clean business refusal is acceptable, a lock error is not
                outcome['correct'] = type(exc).__name__
            finally:
                connections.close_all()

        with mock.patch.object(order_amendment_commit, 'active_refunds', pause_right_after_the_order_row_is_locked):
            threads = [threading.Thread(target=amend), threading.Thread(target=correct)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        self.assertEqual(outcome.get('amend'), 201, outcome)
        self.assertIn(outcome.get("correct"), ("ok", "CourseCompletionError"), outcome)
        self.assertNotIn('1213', str(outcome))
