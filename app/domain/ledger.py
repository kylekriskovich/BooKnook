"""The reading ledger: page-equivalents read per book per day, the one source for every stat,
the calendar, pace and predictions. See docs/ARCHITECTURE-PLAN.md section 3.1."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from app.dates import instant_to_local_date, parse_instant


@dataclass
class LedgerDay:
    day: date
    pages: float  # page-equivalents of new ground covered
    seconds: int  # time spent, any edition
    estimated: bool = False  # spread over the span: the book has no usable sessions
    # Pages and seconds by edition ("ebook", "audiobook", "physical"); not stored, for the book page.
    by_source: dict = field(default_factory=dict, compare=False)

    @property
    def read(self) -> bool:
        """A reading day: pages gained, or a day in the span of a book without sessions."""
        return self.pages > 0 or self.estimated


@dataclass
class _Point:
    at: datetime
    position: Optional[float]  # % of the book reached by the end of the session
    forward: Optional[float]  # % moved when the position is unknown (physical without a count)
    seconds: int
    source: str = "ebook"
    filler: bool = False  # no position (listening): shares the gap up to the next known position
    start: Optional[float] = None  # % at the start, only where it is typed in (physical sessions)


def _instant(value) -> Optional[datetime]:
    parsed = parse_instant(value)
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


# Function Name: build
# Description: One book's ledger: merges every edition's sessions in time order on one
#   high-water progress line, so re-reading or re-listening covered ground adds no pages.
# Parameters:
# - main (list[dict]): Main edition sessions (ebook, or audiobook for an audiobook-only book).
# - audiobook (list[dict]): Paired audiobook sessions.
# - physical (list[dict]): Physical sessions (stat_tiles.physical_session_to_grimmory_shape).
# - length (Optional[int]): Book length in pages (physical count if owned, else page_count).
# - main_is_audiobook (bool): The main edition is an audiobook.
# - end_position (Optional[tuple[str, float]]): (instant, %) known after the last session: 100 at the
#   finish, or Grimmory's current audiobook % while listening. Bounds listening only.
# - span (Optional[tuple[date, date]]): started..finished (or ..today), used when no session gains pages.
# - span_percent (Optional[float]): How much of the book the span covers (100 when finished); None
#   when unknown, which still marks the span's days as read, with no pages.
# - zone (Optional[ZoneInfo]): Zone for day boundaries; defaults to app.dates.DEFAULT_ZONE.
# Returns: list[LedgerDay] sorted by day, days with neither pages nor time left out.
def build(
    main: list[dict],
    audiobook: list[dict],
    physical: list[dict],
    length: Optional[int],
    main_is_audiobook: bool = False,
    end_position: Optional[tuple[str, float]] = None,
    span: Optional[tuple[date, date]] = None,
    span_percent: Optional[float] = None,
    zone: Optional[ZoneInfo] = None,
) -> list[LedgerDay]:
    points: list[_Point] = []

    def add(session: dict, position: Optional[float], forward: Optional[float] = None,
            source: str = "ebook", filler: bool = False) -> None:
        at = _instant(session.get("startTime"))
        if at is None:
            return
        seconds = max(int(session.get("durationSeconds") or 0), 0)
        start = session.get("startProgress") if source == "physical" else None
        points.append(_Point(at, position, forward, seconds, source, filler, start))

    for s in (main if not main_is_audiobook else []):
        add(s, s.get("endProgress"))
    # Grimmory audio sessions carry no position: they share, by minutes, the ground between the
    # known positions around them.
    for s in (main if main_is_audiobook else []) + audiobook:
        add(s, None, source="audiobook", filler=True)
    for s in physical:
        if s.get("endProgress") is not None:
            add(s, s["endProgress"], source="physical")
        elif length and s.get("pageDelta"):
            add(s, None, s["pageDelta"] / length * 100, source="physical")
        else:
            add(s, None, source="physical")
    points.sort(key=lambda p: p.at)
    end_at = _instant(end_position[0]) if end_position else None

    gained = [0.0] * len(points)
    high_water = 0.0
    pending: list[int] = []  # fillers waiting for the next known position

    def share(indexes: list[int], gap: float) -> None:
        nonlocal high_water
        if gap <= 0 or not indexes:
            return
        total = sum(points[k].seconds for k in indexes)
        for k in indexes:
            gained[k] += gap * (points[k].seconds / total if total else 1 / len(indexes))
        high_water += gap

    for i, p in enumerate(points):
        if p.filler:
            pending.append(i)
        elif p.position is not None:
            # Grimmory's progressDelta includes skipping ahead after listening, so the session's
            # own share is by minutes too.
            position = min(p.position, 100.0)
            if p.start is not None:  # typed-in start page: fillers cover only the ground before it
                share(pending, min(p.start, position) - high_water)
                gained[i] = max(position - high_water, 0.0)
            else:
                share(pending + [i], position - high_water)
            high_water = max(high_water, position)
            pending = []
        elif p.forward:
            # A page count without a position: moves forward, but never past the next known one.
            ceiling = next((min(q.position, 100.0) for q in points[i + 1:] if q.position is not None), 100.0)
            gained[i] = min(p.forward, max(ceiling - high_water, 0.0))
            high_water += gained[i]
    if pending and end_position and (end_at is None or end_at >= points[pending[-1]].at):
        share(pending, min(end_position[1], 100.0) - high_water)
    # Fillers after the last known position add time only, until a later sync knows where they got to.

    days: dict[date, LedgerDay] = {}
    for p, g in zip(points, gained):
        day = instant_to_local_date(p.at.isoformat(), zone)
        row = days.setdefault(day, LedgerDay(day, 0.0, 0))
        pages = g / 100 * length if length else 0.0
        row.pages += pages
        row.seconds += p.seconds
        split = row.by_source.setdefault(p.source, [0.0, 0])
        split[0] += pages
        split[1] += p.seconds

    if not any(g > 0 for g in gained) and span:
        start, end = span
        count = (end - start).days + 1
        spread = (min(span_percent, 100.0) / 100 * length / count) if length and span_percent and count > 0 else 0.0
        for offset in range(max(count, 0)):
            d = start + timedelta(days=offset)
            row = days.setdefault(d, LedgerDay(d, 0.0, 0))
            row.pages = spread
            row.estimated = True

    return sorted((r for r in days.values() if r.read or r.seconds > 0), key=lambda r: r.day)
