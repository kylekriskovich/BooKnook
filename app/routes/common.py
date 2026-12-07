"""Helpers shared by more than one route module: schema converters and shelf/session lookups."""

import sqlite3
from datetime import date
from typing import Optional

from fastapi import HTTPException

from app import schemas
from app.domain import pace as pace_domain
from app.domain.ledger import LedgerDay
from app.dates import instant_to_local_date
from app.models import (
    get_audiobook_pairings,
    list_daily_reading,
    list_goal_years,
    list_tbr_entries_with_books,
    search_library_catalog,
)

def _catalog_matches_to_search_results(catalog_matches) -> list[schemas.SearchResultOut]:
    return [
        schemas.SearchResultOut(
            title=entry.title,
            author=", ".join(entry.authors) if entry.authors else None,
            isbn=entry.isbn13 or entry.isbn10,
            cover_url=None,
            published_date=entry.published_date,
            grimmory_id=entry.grimmory_id,
        )
        for entry in catalog_matches
    ]


def _to_book_out(book) -> schemas.BookOut:
    return schemas.BookOut(
        id=book.id,
        title=book.title,
        author=book.author,
        isbn=book.isbn,
        cover_url=book.cover_url,
        published_date=book.published_date,
        page_count=book.page_count,
        cover_color=book.cover_color,
    )


def finished_entries(db_connection, user) -> list[tuple]:
    """The reader's finished entries with their local finish date."""
    return [
        (entry, day)
        for entry in list_tbr_entries_with_books(db_connection, user.id)
        if entry.status == "finished" and entry.finished_at
        and (day := instant_to_local_date(entry.finished_at)) is not None
    ]


def stat_years(db_connection, user, finished: list[tuple], today: date, shown: int) -> list[int]:
    """Years with a goal or a finished book, plus this year and the one shown; newest first."""
    years = {today.year, shown, *list_goal_years(db_connection, user.id), *(day.year for _, day in finished)}
    return sorted(years, reverse=True)


def ledger_days(db_connection, user) -> list[LedgerDay]:
    """The reader's stored ledger rows, every book."""
    return [
        LedgerDay(
            date.fromisoformat(r["day"]), r["pages"], r["seconds"], bool(r["estimated"]),
            by_source={
                source: [r[f"{source}_pages"], r[f"{source}_seconds"]]
                for source in ("ebook", "audiobook", "physical")
                if r[f"{source}_pages"] or r[f"{source}_seconds"]
            },
        )
        for r in list_daily_reading(db_connection, user.id)
    ]


def user_pace(db_connection, user, today: date) -> Optional[pace_domain.Pace]:
    """The reader's pace over their chosen window (Settings), from the stored ledger."""
    days = [(d.day, d.pages) for d in ledger_days(db_connection, user)]
    return pace_domain.pace(days, user.pace_window, today)


def to_pace_out(result: Optional[pace_domain.Pace]) -> Optional[schemas.PaceOut]:
    if result is None:
        return None
    return schemas.PaceOut(pages_per_day=round(result.pages_per_day, 1), window=result.window, label=result.label)


def to_entry_out(entry, predicted_finish: Optional[date] = None) -> schemas.TBREntryOut:
    return schemas.TBREntryOut(
        id=entry.id,
        status=entry.status,
        added_at=entry.added_at,
        book=_to_book_out(entry.book),
        owned=entry.owned,
        has_paired_audiobook=entry.has_paired_audiobook,
        finished_at=entry.finished_at,
        started_at=entry.started_at,
        started_at_manual=entry.started_at_manual,
        rating=entry.rating,
        owns_physical=entry.owns_physical,
        physical_page_count=entry.physical_page_count,
        predicted_month=f"{predicted_finish.year:04d}-{predicted_finish.month:02d}" if predicted_finish else None,
        predicted_finish=predicted_finish,
    )


def to_goal_out(goal) -> "schemas.GoalOut | None":
    if goal is None:
        return None
    return schemas.GoalOut(id=goal.id, year=goal.year, target_count=goal.target_count)


def editable_goal_year(year: int, today: date) -> int:
    # Past years are a read-only archive; next year is allowed so it can be set ahead in December.
    current = today.year
    if not current <= year <= current + 1:
        raise HTTPException(status_code=400, detail=f"Goals can only be set for {current} or {current + 1}")
    return year


def to_tile_out(tile: dict) -> schemas.StatTileOut:
    return schemas.StatTileOut(label=tile["label"], value=tile["value"], sub=tile.get("sub"))


def library_search_results(
    db_connection: sqlite3.Connection,
    query: str,
    *,
    exclude_audiobooks: bool = False,
    exclude_paired_ebooks: bool = False,
) -> schemas.SearchOut:
    # Shared by api_search_library and api_admin_library_search (issue #16), which need different
    # Depends() (household login vs. reverse-proxy-gated admin) but otherwise shape results
    # identically.
    catalog_matches = search_library_catalog(db_connection, query)
    if exclude_audiobooks:
        catalog_matches = [entry for entry in catalog_matches if entry.format != "AUDIOBOOK"]
    if exclude_paired_ebooks:
        already_paired_ebook_ids = set(get_audiobook_pairings(db_connection).values())
        catalog_matches = [
            entry for entry in catalog_matches if entry.grimmory_id not in already_paired_ebook_ids
        ]
    return schemas.SearchOut(query=query, results=_catalog_matches_to_search_results(catalog_matches))
