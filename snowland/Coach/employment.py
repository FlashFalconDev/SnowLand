OUTSIDE_EMPLOYMENT_MESSAGE = '所選教練在上課日期不在職，請改選教練或調整日期。'


def is_employed_on(coach, lesson_date):
    """A blank bound is open and each recorded bound includes its date."""
    return (
        (coach.employment_start is None or coach.employment_start <= lesson_date)
        and (coach.employment_end is None or lesson_date <= coach.employment_end)
    )
