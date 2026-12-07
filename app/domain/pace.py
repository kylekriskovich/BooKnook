"""A reader's pace in pages per day, from the ledger, over the window they chose. The one number
behind estimated finish, TBR predictions and goal projections. See docs/ARCHITECTURE-PLAN.md 3.2."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Optional

WINDOWS = ("last_30", "last_90", "year_average", "last_year")
DEFAULT_WINDOW = "last_90"
LABELS = {
    "last_30": "last 30 days",
    "last_90": "last 90 days",
    "year_average": "this year",
    "last_year": "this time last year",
}


@dataclass(frozen=True)
class Pace:
    pages_per_day: float
    window: str  # the window actually used, which differs from the chosen one after a fallback

    @property
    def label(self) -> str:
        return LABELS[self.window]


def _range(window: str, today: date) -> tuple[date, date]:
    """Inclusive first and last day of a window."""
    if window == "last_30":
        return today - timedelta(days=29), today
    if window == "last_90":
        return today - timedelta(days=89), today
    if window == "year_average":
        return date(today.year, 1, 1), today
    try:
        start = today.replace(year=today.year - 1)
    except ValueError:  # 29 February
        start = today.replace(year=today.year - 1, day=28)
    return start, start + timedelta(days=89)


# Function Name: pace
# Description: Pages per calendar day over the chosen window (reading and non-reading days
#   alike). A window with no pages falls back to the next one in WINDOWS order that has some.
# Parameters:
# - days (Iterable[tuple[date, float]]): (day, pages) ledger rows, any books.
# - window (str): One of WINDOWS.
# - today (date): The reader's today.
# Returns: Pace, or None when no window has any pages.
def pace(days: Iterable[tuple[date, float]], window: str, today: date) -> Optional[Pace]:
    pages_by_day: dict[date, float] = {}
    for day, pages in days:
        pages_by_day[day] = pages_by_day.get(day, 0.0) + pages
    start = WINDOWS.index(window) if window in WINDOWS else WINDOWS.index(DEFAULT_WINDOW)
    for candidate in WINDOWS[start:] + WINDOWS[:start]:
        first, last = _range(candidate, today)
        total = sum(p for d, p in pages_by_day.items() if first <= d <= last)
        if total > 0:
            return Pace(total / ((last - first).days + 1), candidate)
    return None
