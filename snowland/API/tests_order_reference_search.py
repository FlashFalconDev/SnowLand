from django.contrib.auth.models import User
from django.test import TestCase

from API import tests_order_assignment_scope as assignment_fixtures
from booking.models import MemberDetail, ReservationGroup


class OrderReferenceSearchTests(TestCase):
    setUp = assignment_fixtures.OrderAssignmentScopeTests.setUp

    def test_headquarters_can_search_stored_order_reference_without_other_tenants(self):
        reference = 'IMPORTED-SNOW-REFERENCE'
        self.group.order_number = reference
        self.group.save(update_fields=['order_number'])
        ReservationGroup.objects.create(client=self.other_tenant, order_number=reference, name='Other tenant')
        response = self.api.get('/api/admin/snowland/orders/', {'search': reference})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row['id'] for row in response.data['data']['list']], [self.group.pk])

    def test_reference_search_does_not_expand_selected_campus(self):
        reference = 'IMPORTED-SNOW-REFERENCE'
        self.group.order_number = reference
        self.group.save(update_fields=['order_number'])
        response = self.api.get('/api/admin/snowland/orders/', {'search': reference},
                                HTTP_X_CAMPUS_ID=str(self.other_campus.pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['list'], [])

    def test_search_matches_orderer_contact_and_current_participants_once(self):
        unrelated = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        phone = f'+886-900-100-{unrelated.pk:04d}'
        self.group.user = User.objects.create(username='qa-orderer', first_name='Orderer', last_name='Name')
        self.group.booking_contact = {
            'name': 'Booking Contact', 'email': 'booking@example.test', 'phone': phone,
        }
        self.group.save(update_fields=['user', 'booking_contact'])
        for _ in range(2):
            MemberDetail.objects.create(reservation=self.reservation, insurance_data={'full_name': 'Renamed Learner'})
        MemberDetail.objects.create(
            reservation=self.reservation, is_active=False, insurance_data={'full_name': 'Archived Learner'},
        )
        for term in ('Orderer Name', 'Booking Contact', 'booking@example.test', phone, 'Renamed Learner'):
            with self.subTest(term=term):
                response = self.api.get('/api/admin/snowland/orders/', {'search': term})
                self.assertEqual(response.status_code, 200)
                self.assertEqual([row['id'] for row in response.data['data']['list']], [self.group.pk])
        response = self.api.get('/api/admin/snowland/orders/', {'search': 'Archived Learner'})
        self.assertEqual(response.data['data']['total'], 0)

    def test_search_matches_current_legacy_and_numeric_order_ids(self):
        sn = f'{self.group.created_at:%Y%m%d}-{self.group.pk:04d}'
        for reference in (sn, f'SL-{sn}', str(self.group.pk)):
            with self.subTest(reference=reference):
                response = self.api.get('/api/admin/snowland/orders/', {'search': reference})
                self.assertEqual(response.status_code, 200)
                self.assertEqual([row['id'] for row in response.data['data']['list']], [self.group.pk])

    def test_search_matches_legacy_booking_contact(self):
        self.payment.DataJSON = {'contact': {'name': 'Legacy Contact'}}
        self.payment.save(update_fields=['DataJSON'])
        response = self.api.get('/api/admin/snowland/orders/', {'search': 'Legacy Contact'})
        self.assertEqual([row['id'] for row in response.data['data']['list']], [self.group.pk])
