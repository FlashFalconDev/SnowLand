OUTSIDE_EMPLOYMENT_MESSAGE = '教練「{name}」在 {dates} 不在職，請改選教練或調整日期。'
COACH_UNAVAILABLE_MESSAGE = '這位教練這一天沒有開課，請換一天或換教練。'


class CoachOutsideEmployment(ValueError):
    def __init__(self, coach, lesson_dates):
        super().__init__(COACH_UNAVAILABLE_MESSAGE)
        self.coach = coach
        self.lesson_dates = lesson_dates


def is_employed_on(coach, lesson_date):
    """A blank bound is open and each recorded bound includes its date."""
    return (
        (coach.employment_start is None or coach.employment_start <= lesson_date)
        and (coach.employment_end is None or lesson_date <= coach.employment_end)
    )


def outside_employment_message(coach, lesson_dates):
    return OUTSIDE_EMPLOYMENT_MESSAGE.format(
        name=coach.name or f'#{coach.pk}',
        dates='、'.join(day.isoformat() for day in sorted(set(lesson_dates))),
    )


def require_coach_employment(coach, lesson_dates):
    unavailable_dates = [day for day in lesson_dates if not is_employed_on(coach, day)]
    if unavailable_dates:
        raise CoachOutsideEmployment(coach, unavailable_dates)
