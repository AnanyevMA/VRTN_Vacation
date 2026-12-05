from datetime import date
from typing import List, Optional

MIN_PLANNING_YEAR = 2027


def get_today() -> date:
    """Returns today's local date (wrapped for testability)."""
    return date.today()


def get_default_planning_year(today: Optional[date] = None) -> int:
    """Returns the default planning year (>= MIN_PLANNING_YEAR)."""
    cur = today or get_today()
    return max(cur.year, MIN_PLANNING_YEAR)


def get_min_allowed_vacation_date(today: Optional[date] = None) -> date:
    """Returns the earliest date allowed for vacation requests."""
    cur = today or get_today()
    return max(cur, date(MIN_PLANNING_YEAR, 1, 1))


def get_allowed_planning_years(today: Optional[date] = None, span: int = 2) -> List[int]:
    """Returns selectable planning years starting from get_default_planning_year."""
    base = get_default_planning_year(today)
    return [base + i for i in range(max(1, span))]


def validate_vacation_date_bounds(
    start_date: date,
    end_date: Optional[date] = None,
    today: Optional[date] = None,
) -> Optional[str]:
    """
    Validates that a vacation interval is well-ordered, not in 2026 or earlier,
    and not earlier than today's date. Returns a Russian error message or None.
    """
    if end_date is not None and end_date < start_date:
        return "Дата окончания не может быть раньше даты начала."

    cur = today or get_today()
    if start_date.year < MIN_PLANNING_YEAR:
        return (
            f"Подача отпуска на {start_date.year} год закрыта. "
            f"Пожалуйста, выберите даты начиная с {get_default_planning_year(cur)} года."
        )

    if start_date < cur:
        return (
            f"Нельзя выбирать даты отпуска раньше сегодняшней даты ({cur.strftime('%d.%m.%Y')}). "
            f"Пожалуйста, выберите актуальные даты."
        )

    return None
