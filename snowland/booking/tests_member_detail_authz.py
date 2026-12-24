"""Legacy /booking/api/member_detail/ replaces a whole roster: only the owner or scoped staff may."""
from django.contrib.auth.models import User
from django.test import TestCase

from Client.models import Client
from Control.models import TenantStaffMembership
from Resorts.models import Campus

from .models import MemberDetail, Reservation, ReservationGroup


class MemberDetailAuthorizationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Client.objects.create(name='School A', internal_code='school-a')
        cls.other = Client.objects.create(name='School B', internal_code='school-b')
        cls.campus = Campus.objects.create(client=cls.tenant, name='North', code='north')
        cls.far_campus = Campus.objects.create(client=cls.tenant, name='South', code='south')
        cls.owner = User.objects.create_user('owner')
        cls.stranger = User.objects.create_user('stranger')
        cls.group = ReservationGroup.objects.create(client=cls.tenant, campus=cls.campus, user=cls.owner)
        # No lessons: a reservation with bookings currently fails in the unrelated price step.
        cls.reservation = Reservation.objects.create(group=cls.group, number_of_people=1)
        cls.member = MemberDetail.objects.create(reservation=cls.reservation, user=cls.owner, age_range='7-12y')

    def staff(self, name, client=None, campus=None, role='hq_admin', permissions=('order_edit',)):
        user = User.objects.create_user(name)
        membership = TenantStaffMembership.objects.create(
            user=user, client=client or self.tenant, is_manager=True, role=role,
            all_campuses=campus is None, admin_permissions=list(permissions),
        )
        if campus:
            membership.campuses.add(campus)
        return user

    def post(self, user, **extra):
        if user:
            self.client.force_login(user)
        payload = {'user_id': self.owner.pk, 'reservation_pk': self.reservation.pk,
                   'members_data': [{'age_range': '19-24y'}], **extra}
        return self.client.post('/booking/api/member_detail/', payload, content_type='application/json')

    def assertDenied(self, user, status=404):
        self.assertEqual(self.post(user).status_code, status)
        self.assertEqual(list(MemberDetail.all_objects.values_list('pk', 'age_range', 'deleted_at')),
                         [(self.member.pk, '7-12y', None)])
        self.reservation.refresh_from_db()
        self.assertNotEqual(self.reservation.status, 'form_filled')

    def assertSaved(self, user, **extra):
        response = self.post(user, **extra)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(list(MemberDetail.objects.live().values_list('user_id', 'age_range')),
                         [(self.owner.pk, '19-24y')])

    def test_anonymous_is_rejected(self):
        self.assertDenied(None, 401)

    def test_another_customer_is_rejected(self):
        self.assertDenied(self.stranger)

    def test_other_school_staff_is_rejected(self):
        self.assertDenied(self.staff('b-hq', client=self.other))

    def test_order_without_school_is_rejected_even_for_superuser(self):
        ReservationGroup.objects.filter(pk=self.group.pk).update(client=None)
        self.assertDenied(User.objects.create_superuser('platform'))

    def test_other_campus_staff_is_rejected(self):
        self.assertDenied(self.staff('south', campus=self.far_campus, role='assistant'))

    def test_staff_without_order_edit_is_rejected(self):
        self.assertDenied(self.staff('viewer', permissions=('order_view', 'order_payments')))

    def test_campus_order_viewers_are_read_only(self):
        for role in ('campus_manager', 'campus_principal'):
            with self.subTest(role=role):
                self.assertDenied(self.staff(role, campus=self.campus, role=role))

    def test_owner_can_save(self):
        self.assertSaved(self.owner)

    def test_owner_cannot_attribute_members_to_another_account(self):
        self.assertSaved(self.owner, user_id=self.stranger.pk)

    def test_school_staff_can_save_and_member_stays_with_customer(self):
        staff = self.staff('a-hq')
        self.assertSaved(staff, user_id=staff.pk)

    def test_campus_scoped_staff_can_save_own_campus(self):
        self.assertSaved(self.staff('north', campus=self.campus, role='assistant'))
