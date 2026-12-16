from datetime import time, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Control.models import UserProfile
from Coach.models import Coach
from Coursekit.models import CourseCategory, CourseType
from Resorts.models import Campus, OperatingPolicy, Resorts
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

        expected_done = dict(before['done'], resort_id=self.resort_a2.pk)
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

    def test_unfinished_group_is_rejected(self):
        response = self.post(self.superuser, reservation_id=self.pending.pk)
        self.assertEqual(response.status_code, 400)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.resort_id, self.resort_a.pk)
        self.assertEqual(self.group.revisions.count(), 0)

    def test_invalid_targets_and_missing_reason_are_rejected(self):
        for overrides in (
            {'resort_id': self.resort_a.pk},
            {'resort_id': self.resort_b.pk},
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
        self.assertEqual(response.data['data']['resorts'], [{'id': self.resort_a2.pk, 'name': 'A2 雪場'}])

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
