"""The reading ledger: page-equivalents read per book per day, the one source for every stat,
the calendar, pace and predictions. See docs/ARCHITECTURE-PLAN.md section 3.1."""

from __future__ import annotations

from dataclasses import dataclass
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


def _instant(value) -> Optional[datetime]:
    parsed = parse_instant(value)
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


# Function Name: audiobook_positions
# Description: Gives listening sessions a position by spreading each change in the audiobook's
#   overall % (snapshots taken by sync) across the sessions in between, by minutes listened.
#   Sessions before the first snapshot share 0 -> that snapshot; sessions after the last get none.
# Parameters:
# - sessions (list[dict]): Grimmory-shaped audiobook sessions (startTime, durationSeconds).
# - snapshots (list[tuple[str, float]]): (seen_at instant, percent), any order.
# Returns: list of (session, position or None), in time order.
def audiobook_positions(sessions: list[dict], snapshots: list[tuple[str, float]]) -> list[tuple[dict, Optional[float]]]:
    timed = sorted(
        ((at, s) for s in sessions if (at := _instant(s.get("startTime"))) is not None),
        key=lambda t: t[0],
    )
    marks = sorted(((at, p) for raw, p in snapshots if (at := _instant(raw)) is not None and p is not None), key=lambda t: t[0])
    result: list[tuple[dict, Optional[float]]] = []
    previous_pct = 0.0
    i = 0
    for mark_at, mark_pct in marks:
        batch = []
        while i < len(timed) and timed[i][0] <= mark_at:
            batch.append(timed[i][1]); i += 1
        total = sum(max(s.get("durationSeconds") or 0, 0) for s in batch)
        gain = max(mark_pct - previous_pct, 0.0)
        position = previous_pct
        for s in batch:
            share = (max(s.get("durationSeconds") or 0, 0) / total) if total else 1 / len(batch)
            position += gain * share
            result.append((s, position))
        previous_pct = max(previous_pct, mark_pct)
    result.extend((s, None) for _, s in timed[i:])
    return result


# Function Name: build
# Description: One book's ledger: merges every edition's sessions in time order on one
#   high-water progress line, so re-reading or re-listening covered ground adds no pages.
# Parameters:
# - main (list[dict]): Main edition sessions (ebook, or audiobook for an audiobook-only book).
# - audiobook (list[dict]): Paired audiobook sessions.
# - physical (list[dict]): Physical sessions (stat_tiles.physical_session_to_grimmory_shape).
# - length (Optional[int]): Book length in pages (physical count if owned, else page_count).
# - main_is_audiobook (bool): The main edition is an audiobook.
# - audio_snapshots (list[tuple[str, float]]): Audiobook % snapshots for audiobook positions.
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
    audio_snapshots: Optional[list[tuple[str, float]]] = None,
    span: Optional[tuple[date, date]] = None,
    span_percent: Optional[float] = None,
    zone: Optional[ZoneInfo] = None,
) -> list[LedgerDay]:
    snapshots = audio_snapshots or []
    points: list[_Point] = []

    def add(session: dict, position: Optional[float], forward: Optional[float] = None) -> None:
        at = _instant(session.get("startTime"))
        if at is not None:
            points.append(_Point(at, position, forward, max(int(session.get("durationSeconds") or 0), 0)))

    listening = (main if main_is_audiobook else []) + audiobook
    if not main_is_audiobook:
        for s in main:
            add(s, s.get("endProgress"))
    for s, position in audiobook_positions(listening, snapshots):
        add(s, position)
    for s in physical:
        if s.get("endProgress") is not None:
            add(s, s["endProgress"])
        elif length and s.get("pageDelta"):
            add(s, None, s["pageDelta"] / length * 100)
        else:
            add(s, None)
    points.sort(key=lambda p: p.at)

    days: dict[date, LedgerDay] = {}
    high_water = 0.0
    for p in points:
        if p.position is not None:
            gained = max(min(p.position, 100.0) - high_water, 0.0)
            high_water = max(high_water, min(p.position, 100.0))
        elif p.forward:
            gained = min(p.forward, 100.0 - high_water)
            high_water += gained
        else:
            gained = 0.0
        day = instant_to_local_date(p.at.isoformat(), zone)
        row = days.setdefault(day, LedgerDay(day, 0.0, 0))
        row.pages += gained / 100 * length if length else 0.0
        row.seconds += p.seconds

    if not any(r.pages for r in days.values()) and span:
        start, end = span
        count = (end - start).days + 1
        spread = (min(span_percent, 100.0) / 100 * length / count) if length and span_percent and count > 0 else 0.0
        for offset in range(max(count, 0)):
            d = start + timedelta(days=offset)
            row = days.setdefault(d, LedgerDay(d, 0.0, 0))
            row.pages = spread
            row.estimated = True

    return sorted((r for r in days.values() if r.read or r.seconds > 0), key=lambda r: r.day)
