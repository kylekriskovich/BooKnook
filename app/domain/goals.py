"""A year's reading goal by month: books finished and pages read, against the goal's monthly share."""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from app.domain.ledger import LedgerDay


@dataclass
class GoalMonth:
    month: int
    entry_ids: list[int] = field(default_factory=list)
    pages: float = 0.0
    estimated: bool = False
    cumulative_books: int = 0
    target_cumulative: Optional[int] = None  # the goal's share up to the end of this month
    future: bool = False

    @property
    def label(self) -> str:
        return calendar.month_abbr[self.month]


def months(
    year: int,
    finished: list[tuple[int, date]],
    days: list[LedgerDay],
    target: Optional[int],
    today: date,
) -> list[GoalMonth]:
    """Twelve months of `year`: entries finished (entry id, local finish date) and ledger pages."""
    rows = [GoalMonth(month=m, future=date(year, m, 1) > today) for m in range(1, 13)]
    for entry_id, day in sorted(finished, key=lambda f: f[1]):
        if day.year == year:
            rows[day.month - 1].entry_ids.append(entry_id)
    for d in days:
        if d.day.year == year:
            row = rows[d.day.month - 1]
            row.pages += d.pages
            row.estimated = row.estimated or (d.estimated and d.pages > 0)
    total = 0
    for row in rows:
        total += len(row.entry_ids)
        row.cumulative_books = total
        if target:
            row.target_cumulative = round(target * row.month / 12)
    return rows


def busiest_month(rows: list[GoalMonth]) -> Optional[GoalMonth]:
    """The month with the most pages read, or None when nothing was read."""
    best = max(rows, key=lambda r: r.pages, default=None)
    return best if best and best.pages > 0 else None
