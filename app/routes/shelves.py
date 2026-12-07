"""Home page and the reading/wanted/finished shelves."""

import sqlite3
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException

from app import dates, library_check, schemas, stat_tiles
from app.deps import client_today, get_db, require_user
from app.models import (
    get_library_catalog,
    get_linked_editions,
    list_tbr_entries_with_books,
    set_wanted_order,
    User,
)
from app.routes.common import to_entry_out

router = APIRouter()

def _tbr_entries_for_user(db_connection, user_id: int):
    """TBR entries with books, enriched with the library "owned" flag, whether the matched book has
    a paired audiobook edition, and, where the library match has one, its publishedDate — when the
    Grimmory cross-check is configured."""
    entries = list_tbr_entries_with_books(db_connection, user_id)
    if library_check.is_configured(db_connection):
        catalog = get_library_catalog(db_connection)
        paired_ebook_ids = {
            le.ebook_grimmory_id for le in get_linked_editions(db_connection) if le.format == "AUDIOBOOK"
        }
        for entry in entries:
            # resolve_catalog_match, not find_catalog_match - must honor an admin's manual match
            # (POST /api/admin/books/{id}/match), same as the admin "In Library" view does.
            match = library_check.resolve_catalog_match(entry.book, catalog)
            entry.owned = match is not None
            entry.has_paired_audiobook = match is not None and match.grimmory_id in paired_ebook_ids
            if match and match.published_date:
                entry.book.published_date = match.published_date
    return entries


SHELF_STATUSES = ("reading", "wanted", "finished", "abandoned")


def _shelf_label(status: str, year: int) -> str:
    return {
        "reading": "Currently Reading",
        "wanted": "To Be Read",
        "finished": f"Finished in {year}",
        "abandoned": "Abandoned",
    }[status]


def _finished_at_sort_key(entry) -> datetime:
    """Parses finished_at for sorting — see app/dates.py:parse_instant for the format handling —
    so a plain string sort can't misorder entries at their differing suffixes/precision."""
    parsed = dates.parse_instant(entry.finished_at)
    return parsed if parsed is not None else datetime.min.replace(tzinfo=timezone.utc)


def _entries_for_shelf(entries, status: str, year: int):
    """Entries for one shelf — "finished" is further restricted to finished_at falling within
    `year` (matching the "Finished in {year}" label) and sorted most-recently-finished first.
    "wanted" sorts by the user's own manual order instead (see models.py:set_wanted_order)."""
    matching = [e for e in entries if e.status == status]
    if status == "finished":
        matching = [e for e in matching if e.finished_at and e.finished_at.startswith(str(year))]
        matching.sort(key=_finished_at_sort_key, reverse=True)
    elif status == "wanted":
        matching.sort(key=lambda e: e.sort_order)
    return matching


def _shelves_for_user(db_connection, user_id: int, year: int):
    entries = _tbr_entries_for_user(db_connection, user_id)
    shelves = [
        {
            "status": status,
            "label": _shelf_label(status, year),
            "entries": _entries_for_shelf(entries, status, year),
        }
        for status in SHELF_STATUSES
    ]
    # Abandoned only shows on Home while it holds something.
    return [s for s in shelves if s["status"] != "abandoned" or s["entries"]]


# --- home / shelves ---


@router.get("/api/home", response_model=schemas.HomeOut)
def api_home(
    today: date = Depends(client_today),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    shelves = _shelves_for_user(db_connection, user.id, today.year)
    return schemas.HomeOut(
        shelves=[
            schemas.ShelfOut(
                status=shelf["status"],
                label=shelf["label"],
                entries=[to_entry_out(e) for e in shelf["entries"]],
            )
            for shelf in shelves
        ]
    )


def _shelf_out(db_connection, user_id: int, status: str, today: date) -> schemas.ShelfOut:
    all_entries = _tbr_entries_for_user(db_connection, user_id)
    entries = _entries_for_shelf(all_entries, status, today.year)
    # Projected from the full entry list (pace comes from finished books) - only meaningful for
    # the wanted queue itself, so every other shelf/Home's own shelf previews stay marker-free.
    predicted_months = {}
    if status == "wanted":
        progress_by_entry_id = {
            e.id: e.reading_progress_percent
            for e in all_entries
            if e.status == "reading" and e.reading_progress_percent is not None
        }
        predicted_months = stat_tiles.predicted_wanted_queue_months(
            all_entries, today, progress_by_entry_id
        )
    return schemas.ShelfOut(
        status=status,
        label=_shelf_label(status, today.year),
        entries=[to_entry_out(e, predicted_months.get(e.id)) for e in entries],
    )


@router.get("/api/shelf/{status}", response_model=schemas.ShelfOut)
def api_shelf(
    status: str,
    today: date = Depends(client_today),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    if status not in SHELF_STATUSES:
        raise HTTPException(status_code=404, detail="Unknown shelf")
    return _shelf_out(db_connection, user.id, status, today)


@router.post("/api/shelf/wanted/reorder", response_model=schemas.ShelfOut)
def api_reorder_wanted_shelf(
    payload: schemas.ReorderIn,
    today: date = Depends(client_today),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    set_wanted_order(db_connection, user.id, payload.entry_ids)
    return _shelf_out(db_connection, user.id, "wanted", today)
