from django.contrib.auth.models import User
from django.test import TestCase

from .models import MemberDetail, Reservation, ReservationGroup


class RetiredMemberDetailTests(TestCase):
    def test_old_route_cannot_replace_the_orderers_roster(self):
        owner = User.objects.create_user('owner')
        group = ReservationGroup.objects.create(user=owner)
        reservation = Reservation.objects.create(group=group, number_of_people=1)
        member = MemberDetail.objects.create(reservation=reservation, user=owner, age_range='7-12y')
        self.client.force_login(owner)

        response = self.client.post(
            '/booking/api/member_detail/',
            {'reservation_pk': reservation.pk, 'members_data': [{'age_range': '19-24y'}]},
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            list(MemberDetail.objects.live().filter(reservation=reservation).values_list('pk', 'age_range')),
            [(member.pk, '7-12y')],
        )
