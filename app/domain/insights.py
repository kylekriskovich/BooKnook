"""Stats insights over the reading ledger: time periods, format mix, pace trend and when you read.
Pure; see docs/ARCHITECTURE-PLAN.md section 3.7."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

from app.dates import longest_consecutive_run

SOURCES = ("ebook", "audiobook", "physical")
TIMES_OF_DAY = (("Morning", 5, 12), ("Afternoon", 12, 17), ("Evening", 17, 22), ("Night", 22, 5))


@dataclass
class Period:
    key: str  # week, month, year, all
    title: str
    start: date
    end: date
    pages: float = 0.0
    seconds: int = 0
    days_read: int = 0
    estimated: bool = False
    books_finished: int = 0
    usual_pages: Optional[float] = None  # pace x days elapsed, to compare against


def periods(today: date, first_day: Optional[date]) -> list[Period]:
    """This week (Monday on), this month, this year and all time, each ending today."""
    week = today - timedelta(days=today.weekday())
    return [
        Period("week", "This week", week, today),
        Period("month", "This month", today.replace(day=1), today),
        Period("year", "This year", date(today.year, 1, 1), today),
        Period("all", "All time", min(first_day or today, today), today),
    ]


def fill_periods(found: list[Period], days, finished_on: Iterable[date], pages_per_day: Optional[float]) -> None:
    """Totals each period from ledger rows, finished dates and the reader's pace."""
    finished_on = list(finished_on)
    for period in found:
        read = set()
        for row in days:
            if period.start <= row.day <= period.end:
                period.pages += row.pages
                period.seconds += row.seconds
                period.estimated = period.estimated or (row.estimated and row.pages > 0)
                if row.read:
                    read.add(row.day)
        period.days_read = len(read)
        # All time counts every finish, including books read before the first ledger day.
        period.books_finished = sum(
            (period.key == "all" or period.start <= d) and d <= period.end for d in finished_on
        )
        if pages_per_day and period.key != "all":
            period.usual_pages = pages_per_day * ((period.end - period.start).days + 1)


def current_streak(days, today: date) -> int:
    """Consecutive reading days ending today, or yesterday when today has none yet."""
    read = {row.day for row in days if row.read}
    day = today if today in read else today - timedelta(days=1)
    count = 0
    while day in read:
        count += 1
        day -= timedelta(days=1)
    return count


def best_streak(days, start: date, end: date) -> int:
    return longest_consecutive_run({row.day for row in days if row.read and start <= row.day <= end})


def format_mix(days, start: date, end: date) -> dict[str, list]:
    """Pages and seconds per edition over a range; estimated spreads have no edition and are left out."""
    totals = {source: [0.0, 0] for source in SOURCES}
    for row in days:
        if start <= row.day <= end:
            for source, (pages, seconds) in row.by_source.items():
                totals[source][0] += pages
                totals[source][1] += seconds
    return totals


def monthly(days, year: int, today: date) -> list[dict]:
    """Per month of the year (up to today): pages by edition and pages per day."""
    months = []
    for month in range(1, 13):
        first = date(year, month, 1)
        if first > today:
            break
        last = min(date(year, month, calendar.monthrange(year, month)[1]), today)
        mix = format_mix(days, first, last)
        pages = sum(row.pages for row in days if first <= row.day <= last)
        months.append({
            "month": month,
            "pages": pages,
            "pages_per_day": pages / ((last - first).days + 1),
            **{source: mix[source][0] for source in SOURCES},
        })
    return months


def by_weekday(days, start: date, end: date) -> list[float]:
    """Pages per weekday, Monday first."""
    totals = [0.0] * 7
    for row in days:
        if start <= row.day <= end:
            totals[row.day.weekday()] += row.pages
    return totals


def by_time_of_day(sessions: Iterable[tuple[datetime, int]]) -> dict[str, int]:
    """Seconds per part of the day, by local session start."""
    totals = {label: 0 for label, _, _ in TIMES_OF_DAY}
    for start, seconds in sessions:
        hour = start.hour
        for label, begin, finish in TIMES_OF_DAY:
            if (begin <= hour < finish) if begin < finish else (hour >= begin or hour < finish):
                totals[label] += seconds
                break
    return totals
