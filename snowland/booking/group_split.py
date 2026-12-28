"""Pure rules for an explicitly selected reservation partition."""


class SplitBlocked(ValueError):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code = code
        self.status = status


FEE_FIELDS = (
    'course_fee', 'coach_fee', 'language_fee', 'equipment_rental_fee',
    'addon_fee', 'discount_amount', 'total_fee', 'payment_amount',
)


def partition_lessons(bookings, selected_ids):
    """Use current Booking IDs only. Never infer a prior grouping from dates."""
    if (not isinstance(selected_ids, list) or not selected_ids
            or any(type(pk) is not int or pk <= 0 for pk in selected_ids)
            or len(set(selected_ids)) != len(selected_ids)):
        raise SplitBlocked('invalid_selection', '請選擇不重複的堂次', 400)
    selected = set(selected_ids)
    if not selected <= {row.pk for row in bookings}:
        raise SplitBlocked('invalid_selection', '堂次不屬於目前課程，請重新核對', 400)
    retained = [row for row in bookings if row.pk not in selected]
    moved = [row for row in bookings if row.pk in selected]
    if not retained:
        raise SplitBlocked('invalid_selection', '原組必須保留至少一堂課程', 400)
    return retained, moved


def shared_dates(retained, moved):
    return {row.date for row in retained} & {row.date for row in moved}


def check_split_staffing(retained, moved, old_coach_id, new_coach_id):
    if shared_dates(retained, moved) and old_coach_id != new_coach_id:
        raise SplitBlocked('same_day_coach', '同一原組同一天的所有堂次必須由同一位教練上課')


def exact_split_prices(reservation, retained, moved):
    """Only accept charges that can be partitioned without re-pricing or guessing.

    Specified fees and assistance pay are currently de-duplicated per Reservation.
    Discount usage, negotiated totals and additional charges require their own
    source-aware allocation, even if a proportional split would conserve the sum.
    """
    if (reservation.language_fee or reservation.equipment_rental_fee
            or reservation.addon_fee is not None or reservation.discount_amount
            or reservation.discount_code or reservation.discount_name):
        raise SplitBlocked('fee_source_required', '指定費、語言費、裝備、加購或折扣尚需逐堂帳務及薪資來源核對')
    if reservation.total_fee != reservation.course_fee + reservation.coach_fee or reservation.payment_amount != reservation.total_fee:
        raise SplitBlocked('fee_source_required', '現有總額與原課程費不同，需原議價或帳務來源核對')

    from .lesson_coach_fees import imported_order, recorded_lesson_fees, snapshot_has_decision
    bookings = [*retained, *moved]
    if any(snapshot_has_decision(row.fee_snapshot) for row in bookings) and recorded_lesson_fees(
        reservation, bookings, imported=imported_order(reservation.group),
    ) is None:
        raise SplitBlocked('fee_source_required', '缺少可核對的原堂指定費或課程費，請先核對原單')

    def subtotal(rows):
        amounts = []
        for row in rows:
            snapshot = row.fee_snapshot
            if (not isinstance(snapshot, dict) or type(snapshot.get('course')) is not int
                    or snapshot['course'] < 0 or snapshot.get('coach_fee_known') is False
                    or any(snapshot.get(key) for key in ('language', 'equipment', 'addon', 'discount'))
                    or type(snapshot.get('coach', 0)) is not int or snapshot.get('coach', 0) < 0):
                raise SplitBlocked('fee_source_required', '缺少可核對的逐堂計價紀錄')
            amounts.append((snapshot['course'], snapshot.get('coach', 0)))
        return sum(course for course, _ in amounts), sum(coach for _, coach in amounts)

    amounts = [subtotal(rows) for rows in (retained, moved)]
    if sum(course for course, _ in amounts) != reservation.course_fee or sum(coach for _, coach in amounts) != reservation.coach_fee:
        raise SplitBlocked('fee_source_required', '逐堂計價總額與原組費用不符')
    if all(coach for _, coach in amounts):
        raise SplitBlocked('fee_source_required', '指定費分布在兩組，會重複計算指定薪資，缺少單次發放歸屬')
    return [
        {**{field: getattr(reservation, field) for field in FEE_FIELDS},
         'course_fee': course, 'coach_fee': coach, 'total_fee': course + coach, 'payment_amount': course + coach}
        for course, coach in amounts
    ]
