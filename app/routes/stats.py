"""Stats and calendar pages."""

import calendar
import sqlite3
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends

from app import cover_color, dates, library_check, reading_calendar, schemas, stat_tiles
from app.deps import client_today, get_db, require_user
from app.models import (
    get_goal,
    list_goal_years,
    list_tbr_entries_with_books,
    User,
)
from app.routes.common import to_goal_out, to_tile_out

router = APIRouter()


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    """Month arithmetic with year rollover, e.g. (2026, 1, -1) -> (2025, 12)."""
    index = (year * 12 + (month - 1)) + delta
    return index // 12, index % 12 + 1


def _parse_calendar_month(raw: str, today: date) -> tuple[int, int]:
    """Parses a "YYYY-MM" query param, falling back to the given "today"'s month for anything
    missing/malformed rather than erroring — a bad/stale query param shouldn't break the page."""
    if raw:
        try:
            year_str, month_str = raw.split("-", 1)
            year, month = int(year_str), int(month_str)
            if 1 <= month <= 12:
                return year, month
        except ValueError:
            pass
    return today.year, today.month


def _sessions_by_entry_id(db_connection, entries: list) -> dict[int, list[dict]]:
    """Stored ebook + physical sessions per entry, for build_collection_tiles's "Avg pages read"
    (listening carries no real pages)."""
    result = {}
    for entry in entries:
        sessions = library_check.entry_sessions(db_connection, entry)
        result[entry.id] = sessions.main + sessions.physical
    return result


def _calendar_context(db_connection, user: User, year: int, month: int, today: date) -> dict:
    """Shared aggregation behind GET /api/calendar."""
    entries = list_tbr_entries_with_books(db_connection, user.id)
    spans = reading_calendar.month_spans(entries, year, month, today)
    for span in spans:
        cover_color.ensure_cover_color(db_connection, span.entry.book)
    days = reading_calendar.days_active(spans, year, month)
    prev_year, prev_month = _shift_month(year, month, -1)
    next_year, next_month = _shift_month(year, month, 1)

    calendar_tiles = [
        {"label": "Best Streak", "value": f"{reading_calendar.best_streak(days)}d"},
        {"label": "Days Read", "value": str(len(days))},
    ]
    estimated_pages = reading_calendar.estimated_pages(spans, year, month)
    if estimated_pages is not None:
        calendar_tiles.append({"label": "Pages", "value": f"~{estimated_pages}"})
    finished_this_month = [
        entry
        for entry in entries
        if entry.status == "finished"
        and entry.finished_at
        and (parsed := dates.parse_instant(entry.finished_at)) is not None
        and parsed.year == year
        and parsed.month == month
    ]
    month_start = date(year, month, 1)
    month_end = date(year, month, calendar.monthrange(year, month)[1])
    sessions_by_entry_id = _sessions_by_entry_id(db_connection, finished_this_month)
    calendar_tiles += stat_tiles.build_collection_tiles(
        finished_this_month, month_start, month_end, sessions_by_entry_id
    )

    return {
        "calendar_year": year,
        "calendar_month": month,
        "calendar_month_label": f"{calendar.month_name[month]} {year}",
        "calendar_prev": f"{prev_year:04d}-{prev_month:02d}",
        "calendar_next": f"{next_year:04d}-{next_month:02d}",
        "calendar_grid": reading_calendar.calendar_grid(year, month, spans, today),
        "calendar_spans": spans,
        "calendar_tiles": calendar_tiles,
    }


def _to_book_span_out(span) -> schemas.BookSpanOut:
    return schemas.BookSpanOut(
        entry_id=span.entry.id,
        book=schemas.CalendarBookOut(
            id=span.entry.book.id,
            title=span.entry.book.title,
            cover_url=span.entry.book.cover_url,
            cover_color=span.entry.book.cover_color,
        ),
        status=span.entry.status,
        start=span.start,
        end=span.end,
        lane=span.lane,
    )


def _to_day_cell_out(cell) -> schemas.DayCellOut:
    return schemas.DayCellOut(
        date=cell.date,
        in_month=cell.in_month,
        is_today=cell.is_today,
        is_future=cell.is_future,
        active_entry_ids=[span.entry.id for span in cell.active_spans],
        cover_entry_ids=[span.entry.id for span in cell.cover_spans],
        bar_entry_ids=[span.entry.id if span is not None else None for span in cell.bar_spans],
    )


def _to_calendar_out(calendar_context: dict, calendar_view: str) -> schemas.CalendarOut:
    return schemas.CalendarOut(
        year=calendar_context["calendar_year"],
        month=calendar_context["calendar_month"],
        month_label=calendar_context["calendar_month_label"],
        prev_month=calendar_context["calendar_prev"],
        next_month=calendar_context["calendar_next"],
        calendar_view=calendar_view,
        spans=[_to_book_span_out(s) for s in calendar_context["calendar_spans"]],
        grid=[[_to_day_cell_out(c) for c in row] for row in calendar_context["calendar_grid"]],
        tiles=[to_tile_out(t) for t in calendar_context["calendar_tiles"]],
    )


# --- stats / calendar ---

def _stats_tile_groups(db_connection, year: int, finished_this_year: list) -> schemas.StatTileGroupsOut:
    sessions_by_source = {
        entry.id: library_check.entry_sessions(db_connection, entry) for entry in finished_this_year
    }
    reading_plus_physical_by_entry_id = {
        entry_id: sessions.main + sessions.physical for entry_id, sessions in sessions_by_source.items()
    }
    collection_tiles = stat_tiles.build_collection_tiles(
        finished_this_year, date(year, 1, 1), date(year, 12, 31), reading_plus_physical_by_entry_id
    )

    page_count_by_entry_id = {entry.id: entry.book.page_count for entry in finished_this_year}
    reading_sessions_with_page_counts = [
        (session, page_count_by_entry_id[entry_id])
        for entry_id, sessions in sessions_by_source.items()
        for session in sessions.main
    ]
    listening_sessions = [
        session for sessions in sessions_by_source.values() for session in sessions.audiobook
    ]
    physical_sessions = [
        session for sessions in sessions_by_source.values() for session in sessions.physical
    ]
    all_tiles = (
        collection_tiles
        + stat_tiles.reading_session_tiles(reading_sessions_with_page_counts)
        + stat_tiles.listening_session_tiles(listening_sessions)
        + stat_tiles.physical_session_tiles(physical_sessions)
    )
    grouped = stat_tiles.group_stat_tiles(all_tiles)
    tile_groups = schemas.StatTileGroupsOut(
        overview=[to_tile_out(t) for t in grouped["overview"]],
        averages=[to_tile_out(t) for t in grouped["averages"]],
        highlights=[to_tile_out(t) for t in grouped["highlights"]],
    )
    return tile_groups


@router.get("/api/stats", response_model=schemas.StatsOut)
def api_stats(
    today: date = Depends(client_today),
    year: Optional[int] = None,
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    current_year = today.year
    year = year or current_year
    goal = get_goal(db_connection, user.id, year)
    finished = [
        entry
        for entry in list_tbr_entries_with_books(db_connection, user.id)
        if entry.status == "finished" and entry.finished_at
    ]
    finished_this_year = [entry for entry in finished if entry.finished_at.startswith(str(year))]
    years = {current_year, *list_goal_years(db_connection, user.id)}
    years.update(int(entry.finished_at[:4]) for entry in finished if entry.finished_at[:4].isdigit())
    tile_groups = _stats_tile_groups(db_connection, year, finished_this_year)

    return schemas.StatsOut(
        year=year,
        years=sorted(years, reverse=True),
        goal=to_goal_out(goal),
        finished_count=len(finished_this_year),
        tile_groups=tile_groups,
    )


@router.get("/api/calendar", response_model=schemas.CalendarOut)
def api_calendar(
    month: str = "",
    today: date = Depends(client_today),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    resolved_today = today
    cal_year, cal_month = _parse_calendar_month(month, resolved_today)
    calendar_context = _calendar_context(db_connection, user, cal_year, cal_month, resolved_today)
    return _to_calendar_out(calendar_context, user.calendar_view_preference)
