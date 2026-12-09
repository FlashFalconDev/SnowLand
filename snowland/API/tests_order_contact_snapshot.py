from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_operations
from API.admin_serializers import OrderAdminSerializer


class OrderContactSnapshotTests(TestCase):
    setUp = tests_operations.OperationsTests.setUp

    def snapshot(self):
        return {
            'name': '本單聯絡人', 'email': 'contact@example.test', 'phone': '0900000000',
            'messenger_type': 'LINE', 'messenger_id': 'qa-contact',
            'source_ip': '192.0.2.1', 'policy_accepted_at': 'private-audit-value',
        }

    def test_hq_receives_whitelisted_contact_without_replacing_member_identity(self):
        self.group.booking_contact = self.snapshot()
        self.group.save(update_fields=['booking_contact'])
        api = APIClient()
        api.force_authenticate(User.objects.create_superuser('contact-hq', 'hq@example.test', 'test-password'))
        for path in ['/api/admin/snowland/orders/', f'/api/admin/snowland/orders/{self.group.pk}/']:
            response = api.get(path)
            self.assertEqual(response.status_code, 200)
            data = response.data['data']
            row = data['list'][0] if 'list' in data else data
            self.assertEqual(row.get('booking_contact'), {
                key: self.snapshot()[key] for key in ('name', 'email', 'phone', 'messenger_type', 'messenger_id')
            })
            self.assertEqual(row['user_name'], 'student')
            self.assertNotIn('private-audit-value', str(row))
            self.assertNotIn('192.0.2.1', str(row))
        self.assertTrue(OrderAdminSerializer().fields['booking_contact'].read_only)

    def test_legacy_contact_has_safe_name_email_fallback(self):
        row = OrderAdminSerializer(self.group).data
        self.assertEqual(row.get('booking_contact'), {
            'name': self.group.name, 'email': self.user.email, 'phone': '',
            'messenger_type': '', 'messenger_id': '',
        })

    def test_campus_viewer_does_not_receive_contact_snapshot(self):
        self.reservation.bookings.update(date=timezone.localdate() + timedelta(days=1))
        self.group.booking_contact = self.snapshot()
        self.group.save(update_fields=['booking_contact'])
        user = User.objects.create_user('contact-manager')
        profile = user.userprofile
        profile.is_manager = True
        profile.manager_client = self.client_tenant
        profile.admin_permissions = ['orders']
        profile.save()
        profile.campuses.add(self.campus)
        api = APIClient()
        api.force_authenticate(user)
        for role in ('campus_manager', 'campus_principal'):
            profile.role = role
            profile.save(update_fields=['role'])
            for path in ['/api/admin/snowland/orders/', f'/api/admin/snowland/orders/{self.group.pk}/']:
                response = api.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn('booking_contact', str(response.data))
                self.assertNotIn('contact@example.test', str(response.data))
                self.assertNotIn('0900000000', str(response.data))


class OrderDisplayNameTests(TestCase):
    setUp = tests_operations.OperationsTests.setUp

    def row(self, contact, name):
        self.group.booking_contact = contact
        self.group.name = name
        return OrderAdminSerializer(self.group).data

    def test_fallback_order_and_user_name_unchanged(self):
        member = self.user.get_full_name() or self.user.username
        row = self.row({'name': ' 聯絡人甲 '}, '訂單名乙')
        self.assertEqual((row['display_name'], row['user_name']), ('聯絡人甲', member))
        for contact in ({}, {'name': '   '}, {'name': 5}, None):
            row = self.row(contact, ' 訂單名乙 ')
            self.assertEqual((row['display_name'], row['user_name']), ('訂單名乙', member))
        row = self.row({}, '  ')
        self.assertEqual((row['display_name'], row['user_name']), (member, member))

    def test_guest_without_any_name_is_guest(self):
        self.group.user = None
        row = self.row({'name': ' '}, '  ')
        self.assertEqual(row['display_name'], '訪客')
        row = self.row({}, '')
        self.assertEqual((row['display_name'], row['user_name']), ('訪客', '訪客'))

    def test_list_api_has_display_name(self):
        self.group.booking_contact = {'name': '列表聯絡人'}
        self.group.save(update_fields=['booking_contact'])
        api = APIClient()
        api.force_authenticate(User.objects.create_superuser('dn-hq', 'dn@example.test', 'test-password'))
        data = api.get('/api/admin/snowland/orders/').data['data']
        self.assertEqual(data['list'][0]['display_name'], '列表聯絡人')
        self.assertEqual(data['list'][0]['user_name'], 'student')

    def test_real_world_member_name_vs_contact_name(self):
        self.user.first_name = 'Google使用者'
        self.user.save(update_fields=['first_name'])
        row = self.row({'name': '王小明'}, '')
        self.assertEqual((row['display_name'], row['user_name']), ('王小明', 'Google使用者'))

    def test_display_name_is_read_only(self):
        self.assertTrue(OrderAdminSerializer().fields['display_name'].read_only)

    def test_legacy_payment_contact_matches_detail_without_extra_queries(self):
        from booking.models import Payment, ReservationGroup
        self.group.booking_contact = {}
        self.group.name = ''
        self.group.save(update_fields=['booking_contact', 'name'])
        Payment.objects.create(reservation_group=self.group, DataJSON={'contact': {'name': '舊單聯絡人'}})
        api = APIClient()
        api.force_authenticate(User.objects.create_superuser('dn-legacy', 'dnl@example.test', 'test-password'))
        listed = api.get('/api/admin/snowland/orders/').data['data']['list'][0]
        detail = api.get(f'/api/admin/snowland/orders/{self.group.pk}/').data['data']
        self.assertEqual(listed['display_name'], '舊單聯絡人')
        self.assertEqual(listed['display_name'], detail['booking_contact']['name'])
        self.assertEqual(listed['user_name'], 'student')
        # 不預載時不讀 payment（不增加查詢），退回會員名
        fresh = ReservationGroup.objects.select_related('user').get(pk=self.group.pk)
        with self.assertNumQueries(0):
            data = OrderAdminSerializer().get_display_name(fresh)
        self.assertEqual(data, 'student')

    def test_prefetched_payment_contact_costs_zero_queries(self):
        from django.db.models import Prefetch
        from booking.models import Payment, ReservationGroup
        self.group.booking_contact = {}
        self.group.name = ''
        self.group.save(update_fields=['booking_contact', 'name'])
        Payment.objects.create(reservation_group=self.group, DataJSON={'contact': {'name': '預載聯絡人'}})
        group = ReservationGroup.objects.select_related('user').prefetch_related(
            Prefetch('payments', queryset=Payment.objects.live().order_by('-created_at', '-pk'), to_attr='payments_by_recency')
        ).get(pk=self.group.pk)
        with self.assertNumQueries(0):
            self.assertEqual(OrderAdminSerializer().get_display_name(group), '預載聯絡人')
