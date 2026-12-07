"""Stats and calendar pages."""

import calendar
import os
import sqlite3
import time
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends

from app import cover_color, dates, library_check, reading_calendar, schemas, stat_tiles
from app.deps import client_today, get_db, require_user
from app.models import (
    get_goal,
    get_linked_editions_for_ebook,
    list_goal_years,
    list_physical_reading_sessions,
    list_tbr_entries_with_books,
    User,
)
from app.routes.common import to_goal_out, to_tile_out
from app.sources.grimmory import auth as grimmory_auth
from app.sources.grimmory.client import GrimmoryError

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


def _fetch_sessions_by_entry_id(db_connection, user: User, entries: list) -> dict[int, list[dict]]:
    """Ebook + physical reading sessions per entry, for stat_tiles.build_collection_tiles's "Avg
    pages read". Audiobook listening sessions are excluded - they carry no real page data, only a
    percentage-of-ebook-pages estimate, which would skew a pages-read average. A "finished" entry
    with a warm cache costs no Grimmory call at all (library_check.get_or_fetch_reading_sessions);
    only a "reading" one, or a "finished" one still cold, does - so only call this for a bounded
    set of already-finished entries, not the full library."""
    base_url = os.environ.get(grimmory_auth.GRIMMORY_BASE_URL_ENV)
    access_token = grimmory_auth.get_valid_access_token(db_connection, user) if base_url else None
    result: dict[int, list[dict]] = {}
    for entry in entries:
        sessions: list[dict] = []
        if access_token is not None and entry.book.grimmory_book_id:
            try:
                sessions = library_check.get_or_fetch_reading_sessions(
                    db_connection, entry.id, entry.status, library_check.main_book_type(entry.book), base_url, access_token,
                    entry.book.grimmory_book_id,
                )
            except GrimmoryError:
                pass  # logged by GrimmoryClient
        if entry.owns_physical:
            sessions = sessions + [
                stat_tiles.physical_session_to_grimmory_shape(s, entry.physical_page_count)
                for s in list_physical_reading_sessions(db_connection, entry.id)
            ]
        result[entry.id] = sessions
    return result


def _fetch_stats_page_sessions(db_connection, user: User, entries: list) -> dict[int, dict[str, list[dict]]]:
    """Ebook, audiobook, and physical sessions per entry, kept separate by source (unlike
    _fetch_sessions_by_entry_id, which merges ebook+physical for build_collection_tiles's "Avg
    pages read") - powers the Stats page's Reading/Listening/Physical tab stats
    (stat_tiles.reading_session_tiles/listening_session_tiles/physical_session_tiles). Up to two
    Grimmory API calls per entry (ebook + any paired audiobook) once, on top of the calls
    _fetch_sessions_by_entry_id already makes for the same page - a "finished" entry with a warm
    cache costs neither (library_check.get_or_fetch_reading_sessions) - only call this for the
    bounded, already-finished-this-year set, not the full library."""
    base_url = os.environ.get(grimmory_auth.GRIMMORY_BASE_URL_ENV)
    access_token = grimmory_auth.get_valid_access_token(db_connection, user) if base_url else None
    result: dict[int, dict[str, list[dict]]] = {}
    for entry in entries:
        ebook_sessions: list[dict] = []
        audiobook_sessions: list[dict] = []
        if access_token is not None:
            if entry.book.grimmory_book_id:
                try:
                    ebook_sessions = library_check.get_or_fetch_reading_sessions(
                        db_connection, entry.id, entry.status, library_check.main_book_type(entry.book), base_url, access_token,
                        entry.book.grimmory_book_id,
                    )
                except GrimmoryError:
                    pass  # logged by GrimmoryClient
            audiobook_grimmory_id = None
            if entry.book.grimmory_book_id is not None:
                linked = get_linked_editions_for_ebook(db_connection, entry.book.grimmory_book_id)
                audiobook_edition = next((le for le in linked if le.format == "AUDIOBOOK"), None)
                audiobook_grimmory_id = (
                    audiobook_edition.edition_grimmory_id if audiobook_edition else None
                )
            if audiobook_grimmory_id is not None:
                try:
                    audiobook_sessions = library_check.get_or_fetch_reading_sessions(
                        db_connection, entry.id, entry.status, "AUDIOBOOK", base_url, access_token,
                        audiobook_grimmory_id,
                    )
                except GrimmoryError:
                    pass  # logged by GrimmoryClient
        physical_sessions = (
            [
                stat_tiles.physical_session_to_grimmory_shape(s, entry.physical_page_count)
                for s in list_physical_reading_sessions(db_connection, entry.id)
            ]
            if entry.owns_physical
            else []
        )
        result[entry.id] = {
            "ebook": ebook_sessions,
            "audiobook": audiobook_sessions,
            "physical": physical_sessions,
        }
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
    sessions_by_entry_id = _fetch_sessions_by_entry_id(db_connection, user, finished_this_month)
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

# Session-derived stat tiles (build_collection_tiles's "Avg pages read"/"Avg book length" plus
# every *_session_tiles tile, together forming the Stats page's single Overview/Averages/
# Highlights tab group) cost up to 2 Grimmory API calls per finished book with no caching
# upstream, so the grouped result is cached here per (user, year) for a short TTL rather than
# recomputed on every page view. Everything else in StatsOut (goal, finished_count) is a cheap
# local DB read and stays uncached, so editing a goal shows up immediately rather than waiting out
# the TTL. Plain in-process dict, not a DB table - deliberately kept lightweight (see
# conversation) rather than persisting raw session data, which would need its own invalidation/
# sync story.
_STATS_SESSION_CACHE_TTL_SECONDS = 900
_stats_session_cache: dict[tuple[int, int], tuple[float, schemas.StatTileGroupsOut]] = {}


def _cached_stats_tile_groups(
    db_connection, user: User, year: int, finished_this_year: list
) -> schemas.StatTileGroupsOut:
    cache_key = (user.id, year)
    cached = _stats_session_cache.get(cache_key)
    if cached is not None:
        cached_at, cached_groups = cached
        if time.monotonic() - cached_at < _STATS_SESSION_CACHE_TTL_SECONDS:
            return cached_groups

    sessions_by_source = _fetch_stats_page_sessions(db_connection, user, finished_this_year)
    # "Avg pages read"/"Avg book length" (build_collection_tiles) still want ebook+physical merged
    # per Decision 8; derived here rather than fetched a second time via _fetch_sessions_by_entry_id.
    reading_plus_physical_by_entry_id = {
        entry_id: sessions["ebook"] + sessions["physical"] for entry_id, sessions in sessions_by_source.items()
    }
    collection_tiles = stat_tiles.build_collection_tiles(
        finished_this_year, date(year, 1, 1), date(year, 12, 31), reading_plus_physical_by_entry_id
    )

    page_count_by_entry_id = {entry.id: entry.book.page_count for entry in finished_this_year}
    reading_sessions_with_page_counts = [
        (session, page_count_by_entry_id[entry_id])
        for entry_id, sessions in sessions_by_source.items()
        for session in sessions["ebook"]
    ]
    listening_sessions = [
        session for sessions in sessions_by_source.values() for session in sessions["audiobook"]
    ]
    physical_sessions = [
        session for sessions in sessions_by_source.values() for session in sessions["physical"]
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

    _stats_session_cache[cache_key] = (time.monotonic(), tile_groups)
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
    tile_groups = _cached_stats_tile_groups(db_connection, user, year, finished_this_year)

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
