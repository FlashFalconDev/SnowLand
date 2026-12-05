from datetime import timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

from Client.tenant_settings import insurance_cutoff_days


INSURANCE_CUTOFF_MESSAGE = '已超過加保截止時間，無法新增保險。'
INSURANCE_ONLY_FIELDS = ('id_type', 'id_number', 'address')
TAIPEI = ZoneInfo('Asia/Taipei')


def insurance_cutoff_date(tenant):
    return timezone.localdate(timezone=TAIPEI) + timedelta(days=insurance_cutoff_days(tenant))


def insurance_course_dates(reservation):
    if reservation.status in {'cancelled', 'deleted'}:
        return []
    # The reverse booking manager includes archived rows, even when prefetched.
    return sorted({booking.date for booking in reservation.bookings.all() if not booking.is_deleted})


def insurance_intake_closed(member, cutoff, *, dates=None):
    # Honor insurance already requested before cutoff, or already being handled.
    # Checking documents by itself does not create an insurance request.
    if (member.insurance_completed_at or member.insurance_premium_amount
            or member.insurance_processing_status in {'processing', 'insured'}):
        return False
    if dates is None:
        dates = insurance_course_dates(member.reservation)
    return bool(dates and min(dates) <= cutoff)


def changes_insurance_fields(submitted, previous):
    if not isinstance(submitted, dict):
        return False
    previous = previous if isinstance(previous, dict) else {}
    return any(
        str(submitted.get(key) or '').strip() not in ('', str(previous.get(key) or '').strip())
        for key in INSURANCE_ONLY_FIELDS
    )
