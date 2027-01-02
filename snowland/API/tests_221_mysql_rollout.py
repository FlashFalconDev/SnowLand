"""MySQL integration checks for closing lessons and recording backpay."""

from concurrent.futures import ThreadPoolExecutor
from datetime import time as clock, timedelta
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from time import monotonic, sleep

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from API.order_group_split import confirm_group_split, preview_group_split
from API.tests_lesson_completion_and_supplements import LessonWorkflowFixture
from API.tests_order_group_split import SplitSetup
from API.tests_payroll_cross_period import DECEMBER, JANUARY, PayrollCrossPeriodSetup
from Client.models import Client
from Coach.models import CoachPayRule, PayrollCourseSupplement, PayrollStatement
from Coach.payroll import calculate_payroll_statement
from Coach.payroll_supplements import available_supplement_bookings, supplement_amounts, verify_course_supplement
from booking.models import Booking, CourseAlbumAsset, OrderRevision, Reservation


def run_pair(left, right):
    barrier = Barrier(2)

    def work(action):
        try:
            barrier.wait(timeout=10)
            return action()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(work, action) for action in (left, right)]
        return [future.result(timeout=30) for future in futures]


def post_as(actor, url, payload):
    api = APIClient()
    api.force_authenticate(actor)
    response = api.post(url, payload, format="json")
    return response.status_code, response.data


def await_row_lock(thread_id):
    deadline = monotonic() + 6
    while monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT 1 FROM performance_schema.data_lock_waits AS waits
                JOIN performance_schema.threads AS threads
                  ON threads.THREAD_ID = waits.REQUESTING_THREAD_ID
                WHERE threads.PROCESSLIST_ID = %s LIMIT 1
            """, [thread_id])
            if cursor.fetchone():
                return
        sleep(0.03)
    raise AssertionError("The second action did not reach a MySQL row lock.")


def run_in_lock_order(tenant, first, second):
    locked, arriving = Event(), Event()
    waiting_connection = []

    def lock_and_run():
        with transaction.atomic():
            Client.objects.select_for_update().get(pk=tenant.pk)
            locked.set()
            if not arriving.wait(10):
                raise AssertionError("Second operator did not connect.")
            await_row_lock(waiting_connection[0])
            return first()

    def wait_then_run():
        if not locked.wait(10):
            raise AssertionError("First operator did not lock the tenant.")
        with connection.cursor() as cursor:
            cursor.execute("SELECT CONNECTION_ID()")
            waiting_connection.append(cursor.fetchone()[0])
        arriving.set()
        return second()

    return run_pair(lock_and_run, wait_then_run)


class MySQLCheckResults:
    def passed(self):
        print(f"[221 MySQL] {self.id()} assertions passed", flush=True)


@skipUnlessDBFeature("has_select_for_update")
class TwoFinanceOperatorsTests(LessonWorkflowFixture, MySQLCheckResults, TransactionTestCase):
    def test_two_finance_users_store_one_supplement(self):
        self.set_cutoff(None)
        done = self.admin.post(self.admin_complete_url, {"reservation_id": self.reservation.pk}, format="json")
        self.assertEqual(done.status_code, 200, done.data)
        second_finance, _ = self.staff("qa-second-finance", "hq_admin", ["payroll_statements"])
        statement = self.statement("paid")
        url = self.supplement_url(statement)
        payload = self.supplement(statement)
        first, second = run_pair(lambda: post_as(self.finance_user, url, payload),
                                 lambda: post_as(second_finance, url, payload))
        self.assertCountEqual([first[0], second[0]], [200, 201], (first, second))
        saved = PayrollCourseSupplement.objects.get()
        self.assertEqual((saved.booking_id, saved.amount), (self.first.pk, 450))
        self.assertEqual(first[1]["data"]["id"], saved.pk)
        self.assertEqual(second[1]["data"]["id"], saved.pk)
        self.assertIn(saved.verified_by_id, (self.finance_user.pk, second_finance.pk))
        self.passed()


@skipUnlessDBFeature("has_select_for_update")
class SupplementVersusSplitTests(SplitSetup, MySQLCheckResults, TransactionTestCase):
    def exercise(self, first_is_finance):
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline="snowboard",
                                    hourly_rate=1000, specified_fee=500)
        Reservation.objects.filter(pk=self.reservation.pk).update(coach_fee=300, total_fee=4500, payment_amount=4500)
        for lesson, fee in ((self.booking, 1000), (self.second, 2000), (self.third, 1200)):
            Booking.objects.filter(pk=lesson.pk).update(fee_snapshot={"course": fee, "coach": 100})
        start = self.preview(self.preview_body([self.booking.pk], self.alpha.pk))
        self.assertTrue(start["can_confirm"], start)
        initial = self.confirm(start["preview_token"])
        self.assertEqual(initial.status_code, 200, initial.data)
        self.booking.refresh_from_db()
        Reservation.objects.filter(pk=self.booking.reservation_id).update(status="completed")
        self.booking.date = timezone.localdate() - timedelta(days=2)
        self.booking.save(update_fields=["date"])
        statement = PayrollStatement.objects.create(coach=self.alpha, campus=self.campus, status="paid",
            period_start=self.booking.date, period_end=self.booking.date)
        available = available_supplement_bookings(statement)
        award, = supplement_amounts(statement, available)[self.booking.pk]["award_options"]
        self.assertEqual((award["kind"], award["amount"]), ("specified", 500))
        paid_before = list(self.group.payments.order_by("pk").values())

        later = self.preview(self.preview_body([self.second.pk], self.alpha.pk))
        self.assertTrue(later["can_confirm"], later)
        split_args = self.service_args()

        def finance():
            item, created = verify_course_supplement(source_statement=statement, booking_id=self.booking.pk,
                amount=4500, note="QA checked", actor=self.actor, award_keys=[award["key"]])
            return item.pk, created

        def split():
            return confirm_group_split(**split_args, token=later["preview_token"])

        first, second = (finance, split) if first_is_finance else (split, finance)
        first_result, second_result = run_in_lock_order(self.tenant, first, second)
        finance_result, split_result = ((first_result, second_result) if first_is_finance
                                         else (second_result, first_result))
        saved = PayrollCourseSupplement.objects.get()
        self.assertEqual(finance_result, (saved.pk, True))
        self.assertEqual(saved.included_awards, [award])
        self.assertEqual(split_result["moved_booking_ids"], [self.second.pk])
        self.assertEqual(self.group.reservations.live().count(), 3)
        self.assertEqual(list(self.group.payments.order_by("pk").values()), paid_before)

        self.group.reservations.update(status="completed")
        draft = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=self.second.date, period_end=self.third.date)
        self.assertGreater(draft.course_pay, 0)
        self.assertEqual(draft.specified_fees, 0)
        self.assertFalse(draft.lines.filter(line_type="specified").exists())
        self.passed()

    def test_supplement_locks_before_split(self):
        self.exercise(first_is_finance=True)

    def test_split_locks_before_supplement(self):
        self.exercise(first_is_finance=False)




@skipUnlessDBFeature("has_select_for_update")
class SupplementVersusPayrollTests(PayrollCrossPeriodSetup, MySQLCheckResults, TransactionTestCase):
    def exercise(self, first_is_finance):
        Booking.objects.filter(pk__in=(self.booking_1.pk, self.booking_2.pk)).update(is_scheduled=True)
        Reservation.objects.filter(pk=self.reservation.pk).update(status="completed", coach_fee=1000)
        original = PayrollStatement.objects.create(
            coach=self.coach, campus=self.campus, period_start=DECEMBER[0], period_end=DECEMBER[1],
            status="confirmed",
        )
        options = supplement_amounts(original, available_supplement_bookings(original))
        awards = options[self.booking_1.pk]["award_options"]
        self.assertEqual({award["kind"] for award in awards}, {"specified", "assistance"})

        def finance():
            row, created = verify_course_supplement(
                source_statement=original, booking_id=self.booking_1.pk, amount=3000,
                note="QA shared settlement", actor=self.user, award_keys=[award["key"] for award in awards],
            )
            return row.pk, created

        def payroll():
            draft = self.calculate(JANUARY)
            return draft.pk, draft.specified_fees, draft.assistance_pay

        first, second = (finance, payroll) if first_is_finance else (payroll, finance)
        left, right = run_in_lock_order(self.client_tenant, first, second)
        saved, draft_values = (left, right) if first_is_finance else (right, left)
        row = PayrollCourseSupplement.objects.get()
        self.assertEqual(saved, (row.pk, True))
        self.assertCountEqual(row.included_awards, awards)
        self.assertEqual(draft_values[1:], (0, 0) if first_is_finance else (500, 500))
        draft = PayrollStatement.objects.get(pk=draft_values[0])
        if not first_is_finance:
            with self.assertRaisesMessage(ValueError, "重新計算草稿"):
                self.publish(draft)
        recalculated = self.calculate(JANUARY)
        self.assertGreater(recalculated.course_pay, 0)
        self.assertEqual((recalculated.specified_fees, recalculated.assistance_pay), (0, 0))
        self.passed()

    def test_finance_locks_before_payroll_recalculation(self):
        self.exercise(first_is_finance=True)

    def test_payroll_recalculation_locks_before_finance(self):
        self.exercise(first_is_finance=False)


@skipUnlessDBFeature("has_select_for_update")
class PhotoDeletionVersusCompletionTests(LessonWorkflowFixture, MySQLCheckResults, TransactionTestCase):
    def exercise(self, first_is_completion):
        with TemporaryDirectory() as root, self.settings(PRIVATE_COURSE_MEDIA_ROOT=root):
            for lesson in (self.first, self.second):
                Booking.objects.filter(pk=lesson.pk).update(teaching_content="QA lesson")
                self.assertEqual(self.submit_assessment(lesson).status_code, 200)
                photo = self.album_photo(lesson)
                photo.file.storage.save(photo.file.name, ContentFile(b"QA photo"))
                if lesson.pk == self.first.pk:
                    target = photo

            def completion():
                api = APIClient()
                api.force_authenticate(self.coach_user)
                response = api.patch(self.complete_url, {"reservation_id": self.reservation.pk}, format="json")
                return response.status_code, response.data

            def deletion():
                api = APIClient()
                api.force_authenticate(self.admin_user)
                response = api.delete(f"/api/admin/snowland/course-albums/{self.first.pk}/?asset_id={target.pk}")
                return response.status_code, response.data

            first, second = (completion, deletion) if first_is_completion else (deletion, completion)
            results = run_in_lock_order(self.tenant, first, second)
            self.assertEqual([response[0] for response in results], [200, 409] if first_is_completion else [204, 400], results)
            self.reservation.refresh_from_db()
            self.assertEqual(self.reservation.status, "completed" if first_is_completion else "manually_assigned")
            self.assertEqual(CourseAlbumAsset.objects.filter(pk=target.pk).exists(), first_is_completion)
            self.assertEqual(target.file.storage.exists(target.file.name), first_is_completion)
            revisions = OrderRevision.objects.filter(group=self.group, snapshot__has_key="completed_lessons")
            if first_is_completion:
                expected = {"source": "album", "id": target.pk}
                self.assertEqual(revisions.get().snapshot["completed_lessons"][0]["photo"], expected)
            else:
                self.assertIn("本堂私有照片", results[1][1]["msg"])
                self.assertFalse(revisions.exists())
        self.passed()

    def test_course_completion_locks_before_photo_deletion(self):
        self.exercise(first_is_completion=True)

    def test_photo_deletion_locks_before_course_completion(self):
        self.exercise(first_is_completion=False)
