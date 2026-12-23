"""Admin pages: library overview, manual matches, audiobook pairing, service settings.
Only TBR_ADMIN_USERNAME may call these (require_admin on the whole router)."""

import asyncio
import contextlib
import sqlite3
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Response

from app import library_check, schemas, stat_tiles
from app.deps import client_today, get_db, require_admin
from app.models import (
    get_audiobook_pairings,
    pair_audiobook,
    set_book_grimmory_id,
    unpair_audiobook,
    unpair_book_audiobook,
    get_book,
    get_hardcover_api_key,
    get_library_catalog,
    get_library_sync_state,
    get_service_account,
    get_sync_interval_minutes,
    list_aggregate_tbr,
    list_tbr_entries_with_books,
    list_users,
    set_hardcover_api_key,
    set_service_account,
    set_sync_interval_minutes,
)
from app.routes.common import library_search_results, user_pace
from app.sources.grimmory.client import GrimmoryError

router = APIRouter(dependencies=[Depends(require_admin)])

def _requested_row(entry) -> dict:
    """Normalizes an AggregateTBREntry into the plain dict shape schemas.AdminEntryOut expects —
    see _catalog_row for the other source (a full catalog entry has no book id/cover, no
    wanted_by unless it happens to also be requested)."""
    return {
        "id": entry.book.id,
        "title": entry.book.title,
        "author": entry.book.author,
        "cover_url": entry.book.cover_url,
        "wanted_by": entry.wanted_by,
    }


def _catalog_by_grimmory_id(db_connection) -> dict:
    return {c.grimmory_id: c for c in get_library_catalog(db_connection) if c.grimmory_id is not None}


def _catalog_row(catalog_entry, wanted_by: list[str]) -> dict:
    return {
        "title": catalog_entry.title,
        "author": ", ".join(catalog_entry.authors) if catalog_entry.authors else None,
        "cover_url": None,
        "wanted_by": wanted_by,
        "grimmory_id": catalog_entry.grimmory_id,
    }


def _keep_if_blank(new: str, existing: Optional[str]) -> Optional[str]:
    """A blank submitted secret means "leave unchanged" (schemas.py documents this convention) -
    falls back to the existing stored value rather than overwriting it with blank."""
    return new or existing


def _needed_by(db_connection, today: date) -> dict[int, date]:
    """Book id -> the earliest predicted start among the readers whose queue holds it."""
    soonest: dict[int, date] = {}
    for user in list_users(db_connection):
        entries = list_tbr_entries_with_books(db_connection, user.id)
        pace = user_pace(db_connection, user, today)
        if pace is None or not any(e.status == "wanted" for e in entries):
            continue
        progress = {e.id: e.reading_progress_percent for e in entries
                    if e.status == "reading" and e.reading_progress_percent is not None}
        by_entry = {e.id: e.book.id for e in entries}
        for entry_id, (start, _) in stat_tiles.predicted_queue(entries, today, pace.pages_per_day, progress).items():
            book_id = by_entry[entry_id]
            soonest[book_id] = min(start, soonest.get(book_id, start))
    return soonest


def _soonest_first(rows: list[dict], needed_by: dict[int, date]) -> list[dict]:
    for row in rows:
        row["needed_by"] = needed_by.get(row["id"])
    return sorted(rows, key=lambda r: (r["needed_by"] is None, r["needed_by"] or date.max, r["title"].casefold()))


@router.get("/api/admin", response_model=schemas.AdminOut)
def api_admin(today: date = Depends(client_today), db_connection: sqlite3.Connection = Depends(get_db)):
    library_check_enabled = library_check.is_configured(db_connection)
    aggregate_entries = list_aggregate_tbr(db_connection)
    sync_state = None
    needed_entries = [_requested_row(e) for e in aggregate_entries]
    owned_entries = []
    audiobook_entries = []
    if library_check_enabled:
        catalog = get_library_catalog(db_connection)
        sync_state = get_library_sync_state(db_connection)

        # "In library" shows the whole catalog, not just requested-and-owned books.
        wanted_by_for_catalog: dict[int, list[str]] = {}
        needed_entries = []
        manual_owned_rows = []
        manual_audiobook_rows = []
        # Catalog entries already shown via a manual-match row below - skip in the plain pass.
        represented_catalog_ids: set[int] = set()
        for entry in aggregate_entries:
            match = library_check.resolve_catalog_match(entry.book, catalog)
            if match is None:
                needed_entries.append(_requested_row(entry))
            elif entry.book.manual_match_grimmory_id is not None:
                # Manually matched: render using the book's own stored title/author/cover.
                row = _requested_row(entry)
                row["grimmory_id"] = match.grimmory_id
                row["manually_matched"] = True
                if match.format == "AUDIOBOOK":
                    manual_audiobook_rows.append(row)
                else:
                    manual_owned_rows.append(row)
                represented_catalog_ids.add(id(match))
            else:
                wanted_by_for_catalog[id(match)] = entry.wanted_by

        catalog_rows = [
            _catalog_row(c, wanted_by_for_catalog.get(id(c), []))
            for c in catalog
            if id(c) not in represented_catalog_ids and c.format != "AUDIOBOOK"
        ]
        audiobook_catalog_rows = [
            _catalog_row(c, wanted_by_for_catalog.get(id(c), []))
            for c in catalog
            if id(c) not in represented_catalog_ids and c.format == "AUDIOBOOK"
        ]
        owned_entries = sorted(
            manual_owned_rows + catalog_rows, key=lambda row: (row["title"] or "").casefold()
        )
        audiobook_entries = sorted(
            manual_audiobook_rows + audiobook_catalog_rows,
            key=lambda row: (row["title"] or "").casefold(),
        )
        pairings = get_audiobook_pairings(db_connection)
        title_by_grimmory_id = {c.grimmory_id: c.title for c in catalog if c.grimmory_id is not None}
        for row in audiobook_entries:
            row["paired_ebook_title"] = title_by_grimmory_id.get(pairings.get(row["grimmory_id"]))
    needed_entries = _soonest_first(needed_entries, _needed_by(db_connection, today))
    return schemas.AdminOut(
        needed_entries=[schemas.AdminEntryOut(**row) for row in needed_entries],
        owned_entries=[schemas.AdminEntryOut(**row) for row in owned_entries],
        audiobook_entries=[schemas.AdminEntryOut(**row) for row in audiobook_entries],
        library_check_enabled=library_check_enabled,
        last_synced_at=sync_state.last_synced_at if sync_state else None,
        last_error=sync_state.last_error if sync_state else None,
    )


@router.post("/api/admin/library-sync", status_code=204)
async def api_admin_library_sync():
    with contextlib.suppress(GrimmoryError):
        await asyncio.to_thread(library_check.sync_catalog_now)
    return Response(status_code=204)


@router.get("/api/admin/library-search", response_model=schemas.SearchOut)
def api_admin_library_search(
    q: str = "", exclude_audiobooks: bool = False, db_connection: sqlite3.Connection = Depends(get_db)
):
    # Ungated sibling of GET /api/search/library, for an admin not logged into the app itself.
    # exclude_audiobooks (used by the pairing picker) also excludes ebooks already paired.
    return library_search_results(
        db_connection,
        q.strip(),
        exclude_audiobooks=exclude_audiobooks,
        exclude_paired_ebooks=exclude_audiobooks,
    )


@router.post("/api/admin/books/{book_id}/match", status_code=204)
def api_admin_match_book(
    book_id: int,
    payload: schemas.AdminMatchIn,
    db_connection: sqlite3.Connection = Depends(get_db),
):
    book = get_book(db_connection, book_id)
    if book is None:
        raise HTTPException(status_code=404, detail="Not found")

    if payload.grimmory_id is None:
        # Unmatch: clear the pin and recompute grimmory_book_id from the fuzzy matcher (or None).
        catalog = get_library_catalog(db_connection)
        fallback = library_check.find_catalog_match(book.title, book.isbn, book.author, catalog)
        fallback_id = fallback.grimmory_id if fallback else None
        if not set_book_grimmory_id(db_connection, book_id, fallback_id, manual=False):
            set_book_grimmory_id(db_connection, book_id, None)
        return Response(status_code=204)

    target = _catalog_by_grimmory_id(db_connection).get(payload.grimmory_id)
    if target is not None and target.format == "AUDIOBOOK":
        raise HTTPException(
            status_code=422,
            detail="Cannot match to an audiobook edition - use the audiobook pairing screen instead",
        )

    owner_id = library_check.find_owning_book_id(
        db_connection, payload.grimmory_id, exclude_book_id=book_id
    )
    if owner_id is not None:
        owner = get_book(db_connection, owner_id)
        detail = f'Already matched to "{owner.title}"' if owner else "Already matched to another book"
        raise HTTPException(status_code=409, detail=detail)

    set_book_grimmory_id(db_connection, book_id, payload.grimmory_id, manual=True)
    return Response(status_code=204)


@router.post("/api/admin/books/{book_id}/unpair-audiobook", status_code=204)
def api_admin_unpair_book_audiobook(book_id: int, db_connection: sqlite3.Connection = Depends(get_db)):
    entry_ids = unpair_book_audiobook(db_connection, book_id)
    if entry_ids is None:
        raise HTTPException(status_code=404, detail="This book has no paired audiobook")
    for entry_id in entry_ids:
        library_check.recompute_entry(db_connection, entry_id)
    return Response(status_code=204)


@router.post("/api/admin/audiobooks/{audiobook_grimmory_id}/pair", status_code=204)
def api_admin_pair_audiobook(
    audiobook_grimmory_id: int,
    payload: schemas.AdminPairAudiobookIn,
    db_connection: sqlite3.Connection = Depends(get_db),
):
    catalog_by_id = _catalog_by_grimmory_id(db_connection)

    audiobook_entry = catalog_by_id.get(audiobook_grimmory_id)
    if audiobook_entry is None or audiobook_entry.format != "AUDIOBOOK":
        raise HTTPException(status_code=404, detail="Not an audiobook in the current catalog")

    if payload.ebook_grimmory_id is None:
        unpair_audiobook(db_connection, audiobook_grimmory_id)
        return Response(status_code=204)

    ebook_entry = catalog_by_id.get(payload.ebook_grimmory_id)
    if ebook_entry is None:
        raise HTTPException(status_code=404, detail="Ebook not found in the current catalog")
    if ebook_entry.format == "AUDIOBOOK":
        raise HTTPException(status_code=422, detail="Cannot pair to another audiobook")

    # The pair hangs off the local book holding the ebook; one is made if nobody has it yet.
    book_id = library_check.get_or_create_book_for_catalog_entry(db_connection, ebook_entry).id
    try:
        pair_audiobook(db_connection, audiobook_grimmory_id, book_id)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=422, detail="This ebook already has a different audiobook linked")
    return Response(status_code=204)


@router.get("/api/admin/settings", response_model=schemas.AdminSettingsOut)
def api_admin_settings(db_connection: sqlite3.Connection = Depends(get_db)):
    account = get_service_account(db_connection)
    return schemas.AdminSettingsOut(
        service_account=schemas.ServiceAccountOut(username=account.username, password_set=bool(account.password))
        if account
        else None,
        sync_interval_minutes=get_sync_interval_minutes(db_connection) or library_check.DEFAULT_SYNC_INTERVAL_MINUTES,
        hardcover_api_key_set=bool(get_hardcover_api_key(db_connection)),
        default_sync_interval_minutes=library_check.DEFAULT_SYNC_INTERVAL_MINUTES,
    )


@router.post("/api/admin/settings", response_model=schemas.AdminSettingsOut)
def api_admin_settings_save(
    payload: schemas.ServiceAccountIn,
    db_connection: sqlite3.Connection = Depends(get_db),
):
    existing = get_service_account(db_connection)
    resolved_password = _keep_if_blank(payload.password, existing.password if existing else None)
    set_service_account(db_connection, username=payload.username or None, password=resolved_password)
    set_sync_interval_minutes(db_connection, payload.sync_interval_minutes)
    return api_admin_settings(db_connection)


@router.post("/api/admin/settings/hardcover", response_model=schemas.AdminSettingsOut)
def api_admin_settings_save_hardcover(
    payload: schemas.HardcoverSettingsIn,
    db_connection: sqlite3.Connection = Depends(get_db),
):
    resolved_key = _keep_if_blank(payload.hardcover_api_key, get_hardcover_api_key(db_connection))
    set_hardcover_api_key(db_connection, resolved_key)
    return api_admin_settings(db_connection)
