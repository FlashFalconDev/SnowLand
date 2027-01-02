from datetime import date, datetime


HNY_CODE = '2627HNY'
HNY_ORDER_DATE_RANGES = 'hny_2027_order_lesson_date_ranges'
HNY_BOOKING_DEADLINE = datetime.fromisoformat('2027-02-01T00:00:00+08:00')


def uses_hny_order_lesson_dates(rule, enabled):
    return (
        enabled and rule.code.strip().upper() == HNY_CODE and rule.apply_scope == 'ski'
        and rule.discount_type == 'percent' and rule.discount_value == 3
    )


def matching_lesson_dates(ranges, dates):
    bounds = [(date.fromisoformat(row['start']), date.fromisoformat(row['end'])) for row in ranges]
    for day in dates:
        if isinstance(day, str):
            day = datetime.strptime(day, '%Y-%m-%d').date()
        elif isinstance(day, datetime):
            day = day.date()
        yield any(start <= day <= end for start, end in bounds)


def lesson_dates_are_eligible(ranges, dates):
    return not ranges or all(matching_lesson_dates(ranges, dates))


def any_lesson_date_is_eligible(ranges, dates):
    return bool(ranges) and any(matching_lesson_dates(ranges, dates))


def hny_order_date_notice(locale):
    if locale == 'en':
        return 'The discount applies to ski lesson fees only in orders with at least one lesson on an eligible date.'
    if locale == 'ja':
        return '対象日にスキーレッスンが1回以上ある注文に限り、その注文のスキーレッスン料金に割引が適用されます。'
    return '優惠只折抵至少有一堂滑雪課落在優惠日期內的訂單。每筆付款訂單分別判定。'


def discount_date_error(ranges, locale, *, any_order_lesson=False):
    dates = ' / '.join(
        row['start'] if row['start'] == row['end'] else f"{row['start']}–{row['end']}"
        for row in ranges
    )
    if any_order_lesson:
        if locale == 'en':
            return f'At least one ski lesson in the order must be on an eligible date: {dates}.'
        if locale == 'ja':
            return f'各注文に、対象日（{dates}）のスキーレッスンが1回以上必要です。'
        return f'每筆付款訂單須至少有一堂滑雪課落在優惠日期內：{dates}。'
    if locale == 'en':
        return (f'This discount code is valid for lessons on {dates}. '
                'Please book lessons on eligible dates in a separate order.')
    if locale == 'ja':
        return f'この割引コードの対象レッスン日は {dates} です。対象日のレッスンは、対象外の日とは別の注文でご予約ください。'
    return f'此折扣碼可用的上課日期為 {dates}。請將優惠日期的課程分開下單。'
