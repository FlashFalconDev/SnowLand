"""Prepare one learner record per booked place without replacing existing forms."""

from django.db import transaction

from .models import CourseEvaluation, MemberDetail, Reservation


@transaction.atomic
def ensure_reservation_members(reservation):
    reservation = Reservation.objects.live().select_for_update().select_related('group').get(pk=reservation.pk)
    if reservation.status in {'cancelled', 'deleted'}:
        raise ValueError('此課程已取消，無法建立學員資料')
    if reservation.number_of_people < 1:
        raise ValueError('訂單學員人數未設定，請聯繫客服確認')
    members = list(reservation.members.live().order_by('id'))
    for _ in range(max(reservation.number_of_people - len(members), 0)):
        members.append(MemberDetail.objects.create(
            reservation=reservation, user=reservation.group.user,
            filled_by='user', age_range='',
        ))
    if reservation.status == 'completed':
        from .lesson_member_origins import members_for_booking
        for booking in reservation.bookings.live().all():
            for member in members_for_booking(booking):
                CourseEvaluation.objects.get_or_create(
                    booking=booking, member=member,
                    defaults={'coach': reservation.preferred_coach},
                )
    return members
