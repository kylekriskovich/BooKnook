"""One book: detail page, TBR entry edits, physical sessions and the session log."""

import os
import sqlite3
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response

from app import dates, library_check, schemas, stat_tiles
from app.deps import client_today, get_db, owned_entry, require_user
from app.models import (
    TBREntry,
    add_physical_reading_session,
    add_tbr_entry,
    create_book,
    delete_physical_reading_session,
    get_book,
    get_physical_reading_session,
    get_tbr_entry,
    list_physical_reading_sessions,
    list_tbr_entries_with_books,
    remove_tbr_entry,
    set_tbr_entry_finished_at,
    set_tbr_entry_owns_physical,
    set_tbr_entry_physical_page_count,
    set_tbr_entry_started_at,
    soft_delete_cached_reading_session,
    update_physical_reading_session,
    User,
)
from app.routes.common import to_entry_out, to_tile_out, user_pace
from app.sources.grimmory import api as grimmory_api, auth as grimmory_auth
from app.sources.grimmory.client import GrimmoryError

router = APIRouter()

def _find_entry_detail(db_connection, user_id: int, entry_id: int):
    """Looks up one entry within the user's own full entry list — list_tbr_entries_with_books is
    already scoped to WHERE user_id = ?, so finding a match here also proves ownership, no
    separate check needed."""
    return next(
        (e for e in list_tbr_entries_with_books(db_connection, user_id) if e.id == entry_id), None
    )


# --- book detail ---


@router.get("/api/book/{entry_id}", response_model=schemas.BookDetailOut)
def api_book_detail(
    entry_id: int,
    today: date = Depends(client_today),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    resolved_today = today
    entry = _find_entry_detail(db_connection, user.id, entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Not found")

    sessions = library_check.entry_sessions(db_connection, entry)
    entry.has_paired_audiobook = library_check.has_paired_audiobook(db_connection, entry)

    # Physical merges into Reading; listening keeps its own tiles.
    tiles = stat_tiles.build_book_tiles(
        entry, sessions.main + sessions.physical, resolved_today, is_audiobook=False
    )
    audiobook_tiles = stat_tiles.build_book_tiles(
        entry, sessions.audiobook, resolved_today, is_audiobook=True
    )
    progress_percent = entry.reading_progress_percent if entry.status == "reading" else None
    length = library_check.book_length(entry)
    pace = user_pace(db_connection, user, resolved_today) if entry.status == "reading" else None
    if pace:
        finish = stat_tiles.estimated_finish_tile(
            progress_percent, length, pace.pages_per_day, pace.label, resolved_today
        )
        if finish:
            tiles.append(finish)

    ledger_days = library_check.entry_ledger(db_connection, entry, sessions)
    shares: dict[str, list] = {}
    for day in ledger_days:
        for source, (pages, seconds) in day.by_source.items():
            share = shares.setdefault(source, [0.0, 0])
            share[0] += pages
            share[1] += seconds

    def page_of(count):
        return round(progress_percent / 100 * count) if progress_percent is not None and count else None

    return schemas.BookDetailOut(
        entry=to_entry_out(entry),
        tiles=[to_tile_out(t) for t in tiles],
        audiobook_tiles=[to_tile_out(t) for t in audiobook_tiles],
        progress_percent=progress_percent,
        length=length,
        estimated_page=page_of(entry.book.page_count),
        physical_page=page_of(entry.physical_page_count) if entry.owns_physical else None,
        days=[
            schemas.BookDayOut(
                date=day.day,
                pages=round(day.pages, 1),
                estimated=day.estimated,
                **{source: round(pages, 1) for source, (pages, _) in day.by_source.items()},
            )
            for day in ledger_days
        ],
        editions=[
            schemas.EditionShareOut(source=source, pages=round(shares[source][0]), seconds=shares[source][1])
            for source in ("ebook", "audiobook", "physical")
            if source in shares
        ],
        projected_finish=stat_tiles.projected_finish(
            progress_percent, length, pace.pages_per_day if pace else None, resolved_today
        ),
    )


# --- tbr entries ---


@router.post("/api/tbr", response_model=schemas.TBREntryOut, status_code=201)
def api_add_to_tbr(
    payload: schemas.TBRCreateIn,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    book = create_book(
        db_connection,
        title=payload.title,
        author=payload.author or None,
        isbn=payload.isbn or None,
        cover_url=payload.cover_url or None,
        published_date=payload.published_date or None,
    )
    entry = add_tbr_entry(db_connection, user.id, book.id)
    # Fetch the real Grimmory cover in the background, overriding any search-result placeholder.
    if payload.grimmory_id:
        try:
            grimmory_id_int = int(payload.grimmory_id)
        except ValueError:
            grimmory_id_int = None
        if grimmory_id_int is not None:
            background_tasks.add_task(
                library_check.download_cover_for_book_now, book.id, grimmory_id_int
            )
    return to_entry_out(_find_entry_detail(db_connection, user.id, entry.id))


@router.post("/api/tbr/{entry_id}/remove", status_code=204)
def api_remove_from_tbr(
    entry_id: int,
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    entry = get_tbr_entry(db_connection, entry_id)
    if entry and entry.user_id == user.id and entry.status == "abandoned":
        remove_tbr_entry(db_connection, entry_id)  # sync never re-imports an abandoned book
    elif entry and entry.user_id == user.id and entry.status == "wanted":
        # Unassign from Grimmory's Want to Read shelf too, or the next sync's additive shelf-pull
        # (library_check.sync_user_reading_status pass 3) recreates this entry from the shelf.
        base_url = os.environ.get(grimmory_auth.GRIMMORY_BASE_URL_ENV)
        book = get_book(db_connection, entry.book_id)
        if base_url and user.want_to_read_shelf_id is not None and book is not None and book.grimmory_book_id is not None:
            access_token = grimmory_auth.get_valid_access_token(db_connection, user)
            if access_token is not None:
                try:
                    grimmory_api.assign_book_shelves(
                        base_url,
                        access_token,
                        {book.grimmory_book_id},
                        shelves_to_unassign={user.want_to_read_shelf_id},
                    )
                except GrimmoryError:
                    pass  # logged by GrimmoryClient
        remove_tbr_entry(db_connection, entry_id)
    return Response(status_code=204)


@router.post("/api/tbr/{entry_id}/dates", response_model=schemas.TBREntryOut)
def api_set_tbr_dates(
    entry_id: int,
    payload: schemas.TBRDatesIn,
    entry: TBREntry = Depends(owned_entry),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):

    if entry.status in ("reading", "finished"):
        started_at_value = payload.started_at.strip() or None
        set_tbr_entry_started_at(
            db_connection, entry_id, started_at_value, manual=bool(started_at_value)
        )

    finished_at_value = payload.finished_at.strip() or None
    if entry.status == "finished" and finished_at_value:
        finished_date = dates.parse_date(finished_at_value)
        if finished_date is not None:
            set_tbr_entry_finished_at(
                db_connection, entry_id, f"{finished_date.isoformat()}T00:00:00+00:00"
            )
            base_url = os.environ.get(grimmory_auth.GRIMMORY_BASE_URL_ENV)
            book = get_book(db_connection, entry.book_id)
            if base_url and book is not None and book.grimmory_book_id is not None:
                access_token = grimmory_auth.get_valid_access_token(db_connection, user)
                if access_token is not None:
                    try:
                        grimmory_api.update_book_finished_date(
                            base_url, access_token, book.grimmory_book_id, finished_date
                        )
                    except GrimmoryError:
                        pass  # logged by GrimmoryClient
    elif entry.status == "finished":
        set_tbr_entry_finished_at(db_connection, entry_id, None)

    library_check.recompute_entry(db_connection, entry_id)
    return to_entry_out(_find_entry_detail(db_connection, user.id, entry_id))


@router.post("/api/tbr/{entry_id}/physical", response_model=schemas.TBREntryOut)
def api_set_tbr_physical(
    entry_id: int,
    payload: schemas.TBRPhysicalIn,
    entry: TBREntry = Depends(owned_entry),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    set_tbr_entry_owns_physical(db_connection, entry_id, payload.owns_physical)
    library_check.recompute_entry(db_connection, entry_id)
    return to_entry_out(_find_entry_detail(db_connection, user.id, entry_id))


@router.post("/api/tbr/{entry_id}/physical-page-count", response_model=schemas.TBREntryOut)
def api_set_tbr_physical_page_count(
    entry_id: int,
    payload: schemas.TBRPhysicalPageCountIn,
    entry: TBREntry = Depends(owned_entry),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    set_tbr_entry_physical_page_count(db_connection, entry_id, payload.physical_page_count)
    library_check.recompute_entry(db_connection, entry_id)
    return to_entry_out(_find_entry_detail(db_connection, user.id, entry_id))


def _to_physical_session_out(session) -> schemas.PhysicalReadingSessionOut:
    return schemas.PhysicalReadingSessionOut(
        id=session.id,
        start_time=session.start_time,
        end_time=session.end_time,
        start_page=session.start_page,
        end_page=session.end_page,
    )


@router.get(
    "/api/tbr/{entry_id}/physical-sessions",
    response_model=list[schemas.PhysicalReadingSessionOut],
)
def api_list_physical_reading_sessions(
    entry_id: int,
    entry: TBREntry = Depends(owned_entry),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    return [_to_physical_session_out(s) for s in list_physical_reading_sessions(db_connection, entry_id)]


@router.post(
    "/api/tbr/{entry_id}/physical-sessions",
    response_model=schemas.PhysicalReadingSessionOut,
    status_code=201,
)
def api_add_physical_reading_session(
    entry_id: int,
    payload: schemas.PhysicalReadingSessionIn,
    entry: TBREntry = Depends(owned_entry),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    session = add_physical_reading_session(
        db_connection, entry_id, payload.start_time, payload.end_time, payload.start_page, payload.end_page
    )
    library_check.recompute_entry(db_connection, entry_id)
    return _to_physical_session_out(session)


@router.post(
    "/api/tbr/{entry_id}/physical-sessions/{session_id}",
    response_model=schemas.PhysicalReadingSessionOut,
)
def api_update_physical_reading_session(
    entry_id: int,
    session_id: int,
    payload: schemas.PhysicalReadingSessionIn,
    entry: TBREntry = Depends(owned_entry),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    session = get_physical_reading_session(db_connection, session_id)
    if session is None or session.entry_id != entry_id:
        raise HTTPException(status_code=404, detail="Not found")
    update_physical_reading_session(
        db_connection, session_id, payload.start_time, payload.end_time, payload.start_page, payload.end_page
    )
    library_check.recompute_entry(db_connection, entry_id)
    return _to_physical_session_out(get_physical_reading_session(db_connection, session_id))


@router.post("/api/tbr/{entry_id}/physical-sessions/{session_id}/remove", status_code=204)
def api_remove_physical_reading_session(
    entry_id: int,
    session_id: int,
    entry: TBREntry = Depends(owned_entry),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    session = get_physical_reading_session(db_connection, session_id)
    if session is not None and session.entry_id == entry_id:
        delete_physical_reading_session(db_connection, session_id)
    library_check.recompute_entry(db_connection, entry_id)
    return Response(status_code=204)


# --- session log ---


# Function Name: _session_log_for_entry
# Description: Merges ebook + audiobook (from reading_sessions - already kept warm by
#   sync, so this never calls Grimmory itself) and physical sessions into one newest-first log. `pages` uses the same
#   estimation stat_tiles.build_collection_tiles's "Avg pages read" relies on
#   (stat_tiles.session_page_delta) - exact for physical, an estimate for ebook, always None for
#   audiobook (no page concept).
# Parameters:
# - db_connection: Database connection.
# - entry_id (int): Local TBR entry id.
# - page_count (Optional[int]): The book's own page count, for the ebook pages estimate.
# Returns: Session log rows (list[schemas.SessionLogEntryOut]), newest first.
def _session_log_for_entry(
    db_connection, entry_id: int, page_count: Optional[int]
) -> list[schemas.SessionLogEntryOut]:
    rows: list[schemas.SessionLogEntryOut] = []
    for book_type, source in (("EBOOK", "ebook"), ("AUDIOBOOK", "audiobook")):
        for s in library_check.stored_reading_sessions(db_connection, entry_id, book_type):
            pages = stat_tiles.session_page_delta(s, page_count) if source == "ebook" else None
            rows.append(
                schemas.SessionLogEntryOut(
                    source=source,
                    id=s["id"],
                    start_time=s["startTime"],
                    end_time=s.get("endTime"),
                    duration_seconds=s.get("durationSeconds"),
                    end_progress=s.get("endProgress"),
                    progress_delta=s.get("progressDelta"),
                    pages=round(pages) if pages is not None else None,
                )
            )
    for p in list_physical_reading_sessions(db_connection, entry_id):
        rows.append(
            schemas.SessionLogEntryOut(
                source="physical",
                id=p.id,
                start_time=p.start_time,
                end_time=p.end_time,
                start_page=p.start_page,
                end_page=p.end_page,
                pages=p.end_page - p.start_page,
            )
        )
    # Grimmory instants and physical sessions' own ISO instants (frontend's .toISOString()) sort
    # correctly as plain strings - no need to parse them first.
    rows.sort(key=lambda r: r.start_time, reverse=True)
    return rows


@router.get("/api/tbr/{entry_id}/sessions", response_model=list[schemas.SessionLogEntryOut])
def api_session_log(
    entry_id: int,
    entry: TBREntry = Depends(owned_entry),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    book = get_book(db_connection, entry.book_id)
    return _session_log_for_entry(db_connection, entry_id, book.page_count if book else None)


@router.post("/api/tbr/{entry_id}/sessions/{source}/{session_id}/remove", status_code=204)
def api_remove_session_log_entry(
    entry_id: int,
    source: Literal["physical", "ebook", "audiobook"],
    session_id: int,
    entry: TBREntry = Depends(owned_entry),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    if source == "physical":
        session = get_physical_reading_session(db_connection, session_id)
        if session is not None and session.entry_id == entry_id:
            delete_physical_reading_session(db_connection, session_id)
    else:
        # Soft-delete only - Grimmory has no session edit/delete API (confirmed empirically), so
        # this can only exclude the session locally, never fix it upstream. Never resurrected by a
        # future resync (models.add_cached_reading_sessions never touches an existing row).
        soft_delete_cached_reading_session(db_connection, entry_id, session_id, source.upper())
    library_check.recompute_entry(db_connection, entry_id)
    return Response(status_code=204)
