from datetime import date, datetime


def lesson_dates_are_eligible(ranges, dates):
    if not ranges:
        return True
    bounds = [(date.fromisoformat(row['start']), date.fromisoformat(row['end'])) for row in ranges]
    for day in dates:
        if isinstance(day, str):
            day = datetime.strptime(day, '%Y-%m-%d').date()
        elif isinstance(day, datetime):
            day = day.date()
        if not any(start <= day <= end for start, end in bounds):
            return False
    return True


def discount_date_error(ranges, locale):
    dates = ' / '.join(
        row['start'] if row['start'] == row['end'] else f"{row['start']}–{row['end']}"
        for row in ranges
    )
    if locale == 'en':
        return (f'This discount code is valid for lessons on {dates}. '
                'Please book lessons on eligible dates in a separate order.')
    if locale == 'ja':
        return f'この割引コードの対象レッスン日は {dates} です。対象日のレッスンは、対象外の日とは別の注文でご予約ください。'
    return f'此折扣碼可用的上課日期為 {dates}。請將優惠日期的課程分開下單。'
