from django.utils import timezone

from .lesson_member_origins import members_for_booking
from .models import Booking, CourseAlbumAsset, CourseEvaluation


def seed_completion_evidence(reservation, *, assessments=True):
    for booking in reservation.bookings.live():
        Booking.objects.filter(pk=booking.pk).update(teaching_content='QA：本堂練習與複習')
        CourseAlbumAsset.objects.get_or_create(booking=booking, media_type='photo', file=f'course-albums/qa-{booking.pk}.webp')
        if assessments:
            for member in members_for_booking(booking).filter(is_active=True):
                evaluation, _ = CourseEvaluation.objects.get_or_create(booking=booking, member=member, defaults={
                    'coach_id': reservation.preferred_coach_id, 'learning_progress': {'QA': '已完成'},
                })
                if evaluation.completed_at is None:
                    evaluation.completed_at = timezone.now()
                    evaluation.save(update_fields=['completed_at'])
