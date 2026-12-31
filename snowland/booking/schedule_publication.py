from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from Coursekit.models import CourseCategory

from .assessment import UNSUBMITTED_COACH_DRAFT
from .models import Booking, CourseEvaluation, MemberDetail, NotificationDelivery, Reservation


TAIPEI = ZoneInfo('Asia/Taipei')
COACH_PUBLICATION_DAYS = 14
PRIVATE_ORDER_EMAIL_EVENTS = ('order_created', 'payment_confirmed')
GROUP_DETAILS_DISCLOSED = 'group_details_disclosed'


def visible_assignments(prefix=''):
    field = f'{prefix}assignment_unpublished_until'
    return (~Q(**{f'{prefix}status': 'auto_assigned'})
            | Q(**{f'{field}__isnull': True}) | Q(**{f'{field}__lte': timezone.now()}))


def initial_publication_deadline(reservation, bookings, coach, now, *, status):
    if (not bookings or reservation.is_preferred_coach or reservation.scheduling_locked
            or reservation.shared_course_class_id or status != 'auto_assigned'
            or coach.schedule_visibility == 'full'):
        return None
    publication_day = min(booking.date for booking in bookings) - timedelta(days=COACH_PUBLICATION_DAYS)
    deadline = datetime.combine(publication_day, time.min, tzinfo=TAIPEI)
    return deadline if deadline > now else None


def photo_lessons():
    photo = CourseCategory.SERVICE_TYPE_PHOTO
    query = (
        Q(reservation__course_type__category__service_type=photo)
        | Q(reservation__course_template__course_type__category__service_type=photo)
        | Q(course_template__course_type__category__service_type=photo)
        | Q(course_name__icontains='旅拍') | Q(course_type__icontains='旅拍')
    )
    for field in ('reservation__course_type__category__name', 'reservation__course_type__name',
                  'reservation__course_template__name', 'course_type', 'course_name'):
        for name in ('攝影', 'Photo'):
            query |= Q(**{f'{field}__icontains': name})
    return query


def with_course_history(queryset):
    lessons = Booking.all_objects.filter(reservation_id=OuterRef('pk'))
    evaluations = CourseEvaluation.all_objects.filter(booking_id=OuterRef('pk')).exclude(UNSUBMITTED_COACH_DRAFT)
    members = MemberDetail.all_objects.filter(reservation_id=OuterRef('pk'))
    return queryset.filter(
        Exists(lessons.filter(
            Q(Exists(evaluations)) | Q(payroll_lines__isnull=False) | Q(album_assets__isnull=False),
        ))
        | Exists(members.filter(
            Q(filled_by='coach') | Q(insurance_completed_at__isnull=False)
            | Q(waiver_completed_at__isnull=False) | ~Q(waiver_signature='')
            | ~Q(pre_course_answers={}) | Q(insurance_processing_updated_at__isnull=False)
            | Q(insurance_data__has_any_keys=('birth_date', 'id_number', 'emergency_contact', 'waiver_signer_role'))
            | Q(invitation__isnull=False) | Q(online_waiver_signatures__isnull=False)
            | Q(course_document_revisions__isnull=False),
        )),
    )


def movable_assignments(now=None, *, ignore_private_order_emails=False):
    now = now or timezone.now()
    cutoff = (now + timedelta(hours=48)).astimezone(TAIPEI)
    lessons = Booking.objects.live().filter(reservation_id=OuterRef('pk'))
    unsafe = lessons.filter(
        Q(date__lt=cutoff.date()) | Q(date=cutoff.date(), start_time__lte=cutoff.time())
        | Q(is_scheduled=False) | photo_lessons(),
    )
    # A failed send can have reached the external provider. Include historical rows.
    sent_or_attempted = Q(sent_at__isnull=False) | ~Q(status__in=('scheduled', 'cancelled'))
    published = NotificationDelivery.all_objects.filter(group_id=OuterRef('group_id'))
    if ignore_private_order_emails:
        # Email mirrors share their source template, including its event and channel.
        private_order_email = Q(template__channel='email', template__event__in=PRIVATE_ORDER_EMAIL_EVENTS)
        disclosed_group = Q(payload__has_key=GROUP_DETAILS_DISCLOSED, **{f'payload__{GROUP_DETAILS_DISCLOSED}': True})
        legacy_group_url = (
            Q(payload__has_key='in_app_group_url') & ~Q(payload__in_app_group_url='') & ~Q(payload__in_app_group_url=None)
        )
        sent_or_attempted = (sent_or_attempted & ~private_order_email) | disclosed_group | legacy_group_url
    published = published.filter(sent_or_attempted)
    return Reservation.objects.live().filter(
        Exists(lessons), ~Exists(unsafe), ~Exists(published),
        group__client_id__isnull=False, preferred_coach_id__isnull=False,
        is_preferred_coach=False, status='auto_assigned', scheduling_locked=False,
        shared_course_class_id__isnull=True, assignment_unpublished_until__gt=now,
        group__line_group_url='', group__line_group_qr='',
        group__client_id=F('preferred_coach__client_id'),
    ).exclude(pk__in=with_course_history(Reservation.objects.live()).values('pk'))
