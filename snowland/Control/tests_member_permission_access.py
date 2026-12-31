from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from Client.models import Client
from Coach.models import Coach
from Control.models import TenantStaffMembership, UserProfile

URL = '/control/api/manager/member_permission/'


class LegacyMemberPermissionAccessTests(TestCase):
    """The routed endpoint is reserved for platform administrators."""

    def setUp(self):
        self.school = Client.objects.create(name='School A', internal_code='school-a')
        self.other_school = Client.objects.create(name='School B', internal_code='school-b')
        self.member = self.make_user('member')
        self.target = self.make_user('target')
        self.coach = self.make_user('coach', is_coach=True)
        Coach.objects.create(client=self.school, user=self.coach, name='Coach')
        self.manager = self.make_user('manager', school=self.school)
        self.other_manager = self.make_user('other-manager', school=self.other_school)
        self.admin = User.objects.create_superuser('admin', 'admin@example.test')
        self.api = APIClient()

    def make_user(self, name, school=None, is_coach=False):
        user = User.objects.create_user(name, email=f'{name}@example.test')
        UserProfile.objects.filter(user=user).update(
            is_manager=school is not None, manager_client=school, is_coach=is_coach)
        if school:
            TenantStaffMembership.objects.create(
                user=user, client=school, is_manager=True, role='hq_admin')
        return User.objects.get(pk=user.pk)

    def snapshot(self):
        return (
            list(User.objects.order_by('pk').values_list('pk', 'is_superuser', 'is_staff')),
            list(UserProfile.objects.order_by('pk').values()),
            list(TenantStaffMembership.objects.order_by('pk').values()),
        )

    def assert_refused(self, actor, target, status):
        self.api.logout()
        if actor:
            self.api.force_login(actor)
        before = self.snapshot()
        responses = (
            self.api.get(URL, {'id': target.pk}),
            self.api.post(URL, {'id': target.pk, 'is_manager': True, 'is_coach': True}, format='json'),
            self.api.post(URL, f'user_id={target.pk}&is_manager=on&is_coach=on',
                          content_type='application/x-www-form-urlencoded'),
        )
        for response in responses:
            self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(self.snapshot(), before)

    def test_anonymous_is_refused(self):
        self.assert_refused(None, self.target, 401)

    def test_member_is_refused_for_others_and_self(self):
        self.assert_refused(self.member, self.target, 403)
        self.assert_refused(self.member, self.member, 403)

    def test_coach_is_refused_for_others_and_self(self):
        self.assert_refused(self.coach, self.target, 403)
        self.assert_refused(self.coach, self.coach, 403)

    def test_school_managers_are_refused_within_and_across_schools(self):
        self.assert_refused(self.manager, self.target, 403)
        self.assert_refused(self.manager, self.manager, 403)
        self.assert_refused(self.other_manager, self.manager, 403)

    def test_platform_administrator_can_update(self):
        self.api.force_login(self.admin)
        response = self.api.post(
            URL, {'id': self.target.pk, 'is_manager': True, 'is_coach': False}, format='json')
        self.assertEqual(response.json()['code'], 100, response.content)
        profile = UserProfile.objects.get(user=self.target)
        self.assertEqual((profile.is_manager, profile.is_coach), (True, False))
