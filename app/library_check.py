from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from rapidfuzz import fuzz

from app.sources.grimmory import adapter, auth as grimmory_auth
from app import stat_tiles
from app.dates import instant_to_local_date, today_local
from app.domain import ledger
from app.dates import parse_instant
from app.sources.grimmory.api import (
    assign_book_shelves,
    fetch_book,
    fetch_book_cover,
    fetch_catalog_books,
    fetch_reading_sessions_for_book,
    fetch_shelf_books,
    fetch_user_books,
    get_or_create_shelf_by_name,
    get_own_grimmory_user_id,
    list_own_shelves,
    update_book_progress_percent,
)
from app.sources.grimmory.auth import login_service_account as _login_service_account
from app.sources.grimmory.client import GrimmoryError, configured_base_url
from app.models import (
    Book,
    LibraryCatalogEntry,
    add_cached_reading_sessions,
    add_tbr_entry,
    covers_dir,
    create_book,
    find_book_id_claiming_grimmory_id,
    find_book_id_for_grimmory_id,
    get_audiobook_pairings,
    get_book,
    get_connection,
    get_service_account,
    get_sync_interval_minutes,
    get_linked_editions_for_ebook,
    get_tbr_entry,
    get_user,
    is_session_cache_final,
    list_books,
    list_cached_reading_sessions,
    list_physical_reading_sessions,
    list_tbr_entries_with_books,
    list_users,
    mark_session_cache_final,
    remove_tbr_entry,
    replace_daily_reading,
    replace_library_catalog,
    set_book_cover_url,
    cover_versions,
    set_book_format,
    set_book_grimmory_id,
    set_book_page_count,
    set_library_sync_state,
    set_sync_to_device_shelf_id,
    set_tbr_entry_audiobook_progress_percent,
    set_tbr_entry_rating,
    set_tbr_entry_reading_progress_percent,
    set_tbr_entry_started_at,
    set_tbr_entry_status,
    set_want_to_read_shelf_id,
)

logger = logging.getLogger(__name__)

# Grimmory catalog sync + book matching for the library cross-check. The sync account's
# credentials live in the settings table (/admin/settings); its URL is GRIMMORY_BASE_URL.


# Default names for the two Grimmory shelves this app keeps in sync - only used the first time a
# user's shelf id is resolved; after that it's persisted on users.want_to_read_shelf_id/
# sync_to_device_shelf_id.
DEFAULT_WANT_TO_READ_SHELF_NAME = "Want to Read"
DEFAULT_SYNC_TO_DEVICE_SHELF_NAME = "Booknook: Sync to Device"

# Prefix set_book_cover_url always writes - distinguishes an already-downloaded Grimmory cover from
# a search-result placeholder, which should still be replaced once we know the real cover.
COVER_URL_PREFIX = "/covers/"


def _has_local_cover(cover_url: Optional[str]) -> bool:
    return bool(cover_url) and cover_url.startswith(COVER_URL_PREFIX)

DEFAULT_SYNC_INTERVAL_MINUTES = 60
POLL_INTERVAL_WHEN_UNCONFIGURED_SECONDS = 60

COVER_CONTENT_TYPE_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
}

TITLE_MATCH_THRESHOLD = 90
AUTHOR_MATCH_THRESHOLD = 80
TITLE_ONLY_MATCH_THRESHOLD = 95


# Off for now - Grimmory's audiobook session/progress gaps caused duplicate entries/broken stats.
# Every branch gates on format=="AUDIOBOOK", so re-enabling is safe.
AUDIOBOOKS_ENABLED = False


def _is_audiobook(book: dict) -> bool:
    return (book.get("primaryFile") or {}).get("bookType") == "AUDIOBOOK"


# Function Name: _config
# Description: Reads the service account's connection settings, if fully configured.
# Parameters:
# - db_connection: Database connection.
# Returns: (base_url, username, password) tuple, or None if not configured.
def _config(db_connection) -> Optional[tuple[str, str, str]]:
    base_url = configured_base_url()
    account = get_service_account(db_connection)
    if not (base_url and account and account.is_complete):
        return None
    return base_url.rstrip("/"), account.username, account.password

# Function Name: is_configured
# Description: Checks whether the Grimmory library-check connection is configured.
# Parameters:
# - db_connection: Database connection.
# Returns: True if configured, False otherwise.
def is_configured(db_connection) -> bool:
    return _config(db_connection) is not None

# Function Name: _sync_interval_seconds
# Description: Reads the configured catalog sync interval, in seconds.
# Parameters:
# - db_connection: Database connection.
# Returns: Sync interval in seconds (int)
def _sync_interval_seconds(db_connection) -> int:
    return (get_sync_interval_minutes(db_connection) or DEFAULT_SYNC_INTERVAL_MINUTES) * 60

# Function Name: _book_to_catalog_entry
# Description: Converts a raw Grimmory book dict into a LibraryCatalogEntry.
# Parameters:
# - book (dict): Raw book payload from the Grimmory API.
# Returns: Converted catalog entry (LibraryCatalogEntry)
def _book_to_catalog_entry(book: dict) -> LibraryCatalogEntry:
    metadata = book.get("metadata") or {}
    return LibraryCatalogEntry(
        title=metadata.get("title") or "",
        isbn13=metadata.get("isbn13"),
        isbn10=metadata.get("isbn10"),
        authors=metadata.get("authors") or [],
        published_date=metadata.get("publishedDate"),
        grimmory_id=book.get("id"),
        format=(book.get("primaryFile") or {}).get("bookType"),
        cover_updated_on=metadata.get("coverUpdatedOn"),
    )

# Function Name: _create_book_from_catalog_entry
# Description: Creates a local book from a catalog entry - the same field mapping needed each time
#   sync_user_reading_status mints a new local book from a Grimmory catalog match.
# Parameters:
# - db_connection: Database connection.
# - catalog_entry (LibraryCatalogEntry): Source catalog entry (title must be non-empty).
# Returns: The newly created book (Book)
def get_or_create_book_for_catalog_entry(db_connection, catalog_entry: LibraryCatalogEntry) -> Book:
    """The local book already holding this Grimmory book, else a new one (issue #22: never a
    second copy of the same Grimmory book)."""
    if catalog_entry.grimmory_id is not None:
        existing_id = find_book_id_for_grimmory_id(db_connection, catalog_entry.grimmory_id)
        if existing_id is not None:
            return get_book(db_connection, existing_id)
    book = create_book(
        db_connection,
        title=catalog_entry.title,
        author=", ".join(catalog_entry.authors) or None,
        isbn=catalog_entry.isbn13 or catalog_entry.isbn10,
        published_date=catalog_entry.published_date,
    )
    if catalog_entry.grimmory_id is not None and book.grimmory_book_id is None:
        set_book_grimmory_id(db_connection, book.id, catalog_entry.grimmory_id)
        book = get_book(db_connection, book.id)
    return book

# Function Name: fetch_catalog
# Description: Logs into Grimmory and fetches the full book catalog.
# Parameters:
# - db_connection: Database connection.
# Returns: The current Grimmory catalog (list[LibraryCatalogEntry])
def fetch_catalog(db_connection) -> list[LibraryCatalogEntry]:
    config = _config(db_connection)
    if config is None:
        raise GrimmoryError("Grimmory API is not configured")
    base_url, username, password = config
    token, books = fetch_catalog_books(base_url, username, password)
    entries = [_book_to_catalog_entry(book) for book in books]
    # Backfill grimmory_book_id/covers for any locally-known book that matches - reuses the
    # read-only service account's token, so this runs unattended without a user being logged in.
    _apply_catalog_matches_to_local_books(db_connection, base_url, token, entries)
    return entries

# Function Name: _apply_catalog_matches_to_local_books
# Description: For every local book that matches a freshly-fetched Grimmory catalog entry, records
#   the grimmory id and best-effort fills in the real cover if one isn't already local.
# Parameters:
# - db_connection: Database connection.
# - base_url (str): Grimmory base URL.
# - access_token (str): The read-only service account's access token.
# - catalog (list[LibraryCatalogEntry]): Freshly-fetched catalog, with grimmory_id populated.
# Returns: None
def _apply_catalog_matches_to_local_books(
    db_connection, base_url: str, access_token: str, catalog: list[LibraryCatalogEntry]
) -> None:
    versions = cover_versions(db_connection)
    for book in list_books(db_connection):
        match = resolve_catalog_match(book, catalog)
        if match is None or match.grimmory_id is None:
            continue
        set_book_grimmory_id(db_connection, book.id, match.grimmory_id)
        stale = match.cover_updated_on is not None and versions.get(book.id) != match.cover_updated_on
        if not _has_local_cover(book.cover_url) or stale:
            _maybe_download_cover(
                db_connection, base_url, access_token, book.id, match.grimmory_id, match.cover_updated_on
            )

# Function Name: _normalize_isbn
# Description: Normalizes an ISBN for comparison (strips hyphens, lowercases).
# Parameters:
# - isbn (str): Raw ISBN string.
# Returns: Normalized ISBN (str)
def _normalize_isbn(isbn: str) -> str:
    return isbn.replace("-", "").strip().lower()

# Function Name: find_catalog_match
# Description: Finds the catalog entry a given TBR book appears to already match, if any.
# Parameters:
# - title (str): TBR book title.
# - isbn (Optional[str]): TBR book ISBN, if known.
# - author (Optional[str]): TBR book author, if known.
# - catalog (list[LibraryCatalogEntry]): Catalog entries to search.
# Returns: Matching catalog entry, or None if no match is found.
def find_catalog_match(
    title: str, isbn: Optional[str], author: Optional[str], catalog: list[LibraryCatalogEntry]
) -> Optional[LibraryCatalogEntry]:
    # Audiobooks share metadata with their ebook counterpart, so exclude them here to avoid
    # auto-matching a book as owned via an edition that isn't actually readable. Explicit admin
    # pairings (audiobook editions) bypass this via resolve_catalog_match instead.
    catalog = [entry for entry in catalog if entry.format != "AUDIOBOOK"]
    if isbn:
        normalized = _normalize_isbn(isbn)
        for entry in catalog:
            if entry.isbn13 and _normalize_isbn(entry.isbn13) == normalized:
                return entry
            if entry.isbn10 and _normalize_isbn(entry.isbn10) == normalized:
                return entry

    for entry in catalog:
        title_score = fuzz.token_sort_ratio(title, entry.title)
        if not author:
            if title_score >= TITLE_ONLY_MATCH_THRESHOLD:
                return entry
            continue
        if title_score < TITLE_MATCH_THRESHOLD:
            continue
        author_score = fuzz.token_sort_ratio(author, ", ".join(entry.authors))
        if author_score >= AUTHOR_MATCH_THRESHOLD:
            return entry

    return None

# Function Name: resolve_catalog_match
# Description: Finds the catalog entry a book should be considered to own - manual pin, then
#   known grimmory_book_id, then the fuzzy matcher, in priority order.
# Parameters:
# - book (Book): The local book to resolve a match for.
# - catalog (list[LibraryCatalogEntry]): Catalog entries to search.
# Returns: Matching catalog entry, or None if no match is found.
def resolve_catalog_match(book: Book, catalog: list[LibraryCatalogEntry]) -> Optional[LibraryCatalogEntry]:
    if book.manual_match_grimmory_id is not None:
        # Looked up by grimmory_id in the given catalog, not book.grimmory_book_id (which may be
        # stale) - returns None rather than guessing if the pin no longer resolves.
        for entry in catalog:
            if entry.grimmory_id == book.manual_match_grimmory_id:
                return entry
        return None
    if book.grimmory_book_id is not None:
        # Stable once matched - trust it over redoing the fuzzy scan; falls through if stale.
        for entry in catalog:
            if entry.grimmory_id == book.grimmory_book_id:
                return entry
    return find_catalog_match(book.title, book.isbn, book.author, catalog)

# Function Name: find_owning_book_id
# Description: Finds which local book (if any) already claims a given Grimmory catalog id (manual
#   match or auto-match) - used to block a duplicate claim.
# Parameters:
# - db_connection: Database connection.
# - grimmory_id (int): The Grimmory book id being claimed.
# - exclude_book_id (Optional[int]): A book id to skip - lets a book be re-confirmed against its
#   own already-matched entry without tripping the conflict check.
# Returns: The owning book's local id, or None if unowned.
def find_owning_book_id(
    db_connection, grimmory_id: int, exclude_book_id: Optional[int] = None
) -> Optional[int]:
    # Indexed WHERE query (models.find_book_id_claiming_grimmory_id) rather than a full-table scan
    # (issue #17) - the source of truth is each book's own persisted claim (manual pin, else
    # grimmory_book_id), not a possibly-stale freshly-loaded catalog list.
    return find_book_id_claiming_grimmory_id(db_connection, grimmory_id, exclude_book_id)

# Function Name: get_or_fetch_reading_sessions
# Description: Serves a book's reading sessions from the local cache when possible. A "finished"
#   entry's cache is only trusted once a live fetch made after the finish has settled marked it final
#   (a non-empty cache alone may predate the last sessions); everything else live-fetches and upserts.
# Parameters:
# - db_connection: Database connection.
# - entry_id (int): Local TBR entry these sessions cache under.
# - entry_status (str): The entry's current status ("finished" enables the cache-only path).
# - book_type (str): "EBOOK" or "AUDIOBOOK" - which of the entry's editions this is.
# - base_url (str): Grimmory base URL.
# - access_token (str): The calling user's own access token.
# - grimmory_book_id (int): Grimmory's own id for this edition.
# Returns: The stored sessions after any fetch (stored_reading_sessions). Raises GrimmoryError
#   when a live fetch is needed and fails.
def get_or_fetch_reading_sessions(
    db_connection,
    entry_id: int,
    entry_status: str,
    book_type: str,
    base_url: str,
    access_token: str,
    grimmory_book_id: int,
) -> list[dict]:
    if not (entry_status == "finished" and is_session_cache_final(db_connection, entry_id, book_type)):
        sessions = fetch_reading_sessions_for_book(base_url, access_token, grimmory_book_id)
        add_cached_reading_sessions(db_connection, entry_id, book_type, sessions)
        if entry_status == "finished" and _finish_has_settled(db_connection, entry_id):
            mark_session_cache_final(db_connection, entry_id, book_type)
    return stored_reading_sessions(db_connection, entry_id, book_type)


@dataclass
class EntrySessions:
    """A book's stored sessions by edition, merged and ready for stat_tiles."""
    main: list[dict]
    audiobook: list[dict]
    physical: list[dict]

    @property
    def all(self) -> list[dict]:
        return self.main + self.audiobook + self.physical


def has_paired_audiobook(db_connection, entry) -> bool:
    gid = entry.book.grimmory_book_id
    return gid is not None and _paired_audiobook_grimmory_id(db_connection, gid) is not None


# Function Name: entry_sessions
# Description: Loads an entry's sessions from local storage only - never calls Grimmory.
# Parameters:
# - db_connection: Database connection.
# - entry (TBREntryDetail): The entry, with its book.
# Returns: EntrySessions (main edition, paired audiobook, physical)
def entry_sessions(db_connection, entry) -> EntrySessions:
    main = (
        stored_reading_sessions(db_connection, entry.id, main_book_type(entry.book))
        if entry.book.grimmory_book_id else []
    )
    audiobook = (
        stored_reading_sessions(db_connection, entry.id, "AUDIOBOOK")
        if has_paired_audiobook(db_connection, entry) else []
    )
    physical = (
        [stat_tiles.physical_session_to_grimmory_shape(s, entry.physical_page_count)
         for s in list_physical_reading_sessions(db_connection, entry.id)]
        if entry.owns_physical else []
    )
    return EntrySessions(main, audiobook, physical)


# Function Name: recompute_entry
# Description: Re-derives an entry's stored started_at (unless set by hand), reading progress and
#   daily ledger from its stored sessions. Local only; run after sync and after local edits.
# Parameters:
# - db_connection: Database connection.
# - entry_id (int): Local TBR entry id.
# - entry (Optional[TBREntryDetail]): The entry, when the caller already has it.
# Returns: None
def recompute_entry(db_connection, entry_id: int, entry=None) -> None:
    if entry is None:
        stored = get_tbr_entry(db_connection, entry_id)
        if stored is None:
            return
        entry = next(e for e in list_tbr_entries_with_books(db_connection, stored.user_id) if e.id == entry_id)
    sessions = entry_sessions(db_connection, entry)
    if not entry.started_at_manual:
        firsts = [
            d for d in (stat_tiles.first_meaningful_session_date(s)
                        for s in (sessions.main, sessions.audiobook, sessions.physical))
            if d is not None
        ]
        if firsts and min(firsts).isoformat() != entry.started_at:
            set_tbr_entry_started_at(db_connection, entry.id, min(firsts).isoformat(), manual=False)
    audiobook_fallback = entry.audiobook_progress_percent if has_paired_audiobook(db_connection, entry) else None
    progress, _ = stat_tiles.progress_and_estimated_page(
        entry, [sessions.main, sessions.physical, sessions.audiobook], [None, None, audiobook_fallback]
    )
    set_tbr_entry_reading_progress_percent(db_connection, entry.id, progress)
    entry.reading_progress_percent = progress
    replace_daily_reading(db_connection, entry.id, entry_ledger(db_connection, entry, sessions))


# Function Name: book_length
# Description: Pages a book's progress % is measured against: the reader's physical copy when
#   they own one with a page count, else the book's page_count.
# Parameters:
# - entry (TBREntryDetail): The entry, with its book.
# Returns: Page count, or None when unknown (int)
def book_length(entry) -> Optional[int]:
    if entry.owns_physical and entry.physical_page_count:
        return entry.physical_page_count
    return entry.book.page_count


# Function Name: entry_ledger
# Description: Builds an entry's daily ledger from its stored sessions (see app/domain/ledger.py).
# Parameters:
# - db_connection: Database connection.
# - entry (TBREntryDetail): The entry, with its book.
# - sessions (EntrySessions): Its stored sessions.
# Returns: list[ledger.LedgerDay]
def _end_position(entry) -> Optional[tuple[str, float]]:
    """Where the book stands after its last session: done at the finish, or Grimmory's current
    audiobook % while it's being listened to."""
    if entry.status == "finished" and entry.finished_at:
        return entry.finished_at, 100.0
    if entry.status == "reading" and entry.audiobook_progress_percent is not None:
        return datetime.now(timezone.utc).isoformat(), entry.audiobook_progress_percent
    return None


def entry_ledger(db_connection, entry, sessions: "EntrySessions") -> list:
    if entry.status == "wanted":
        return []
    span, span_percent = None, None
    start = instant_to_local_date(entry.started_at) if entry.started_at else None
    if entry.status == "reading":
        end, span_percent = today_local(), entry.reading_progress_percent
    else:  # finished, or abandoned (finished_at holds when)
        end = instant_to_local_date(entry.finished_at) if entry.finished_at else None
        span_percent = 100.0 if entry.status == "finished" else None
    if start and end and end >= start:
        span = (start, end)
    return ledger.build(
        sessions.main,
        sessions.audiobook,
        sessions.physical,
        book_length(entry),
        main_is_audiobook=main_book_type(entry.book) == "AUDIOBOOK",
        end_position=_end_position(entry),
        span=span,
        span_percent=span_percent,
    )


# Function Name: refresh_entry_sessions
# Description: Fetches an entry's Grimmory sessions (main edition and paired audiobook) into
#   storage, then recomputes it. A failed fetch keeps what is stored.
# Parameters:
# - db_connection: Database connection.
# - entry (TBREntryDetail): The entry, with its book.
# - base_url (str): Grimmory base URL.
# - access_token (str): The user's Grimmory access token.
# Returns: None
def refresh_entry_sessions(db_connection, entry, base_url: str, access_token: str) -> None:
    editions = []
    if entry.book.grimmory_book_id:
        editions.append((entry.book.grimmory_book_id, main_book_type(entry.book)))
        audiobook_id = _paired_audiobook_grimmory_id(db_connection, entry.book.grimmory_book_id)
        if audiobook_id is not None:
            editions.append((audiobook_id, "AUDIOBOOK"))
    for grimmory_id, book_type in editions:
        try:
            get_or_fetch_reading_sessions(
                db_connection, entry.id, entry.status, book_type, base_url, access_token, grimmory_id
            )
        except GrimmoryError:
            pass  # logged by GrimmoryClient
    recompute_entry(db_connection, entry.id)


def main_book_type(book: Book) -> str:
    """Session type of a book's main edition: "AUDIOBOOK" only for an audiobook-only book."""
    return "AUDIOBOOK" if book.format == "AUDIOBOOK" else "EBOOK"


def stored_reading_sessions(db_connection, entry_id: int, book_type: str) -> list[dict]:
    """An edition's stored Grimmory sessions as BooKnook uses them: hidden ones left out,
    fragments merged (adapter.merge_fragments)."""
    return adapter.merge_fragments(list_cached_reading_sessions(db_connection, entry_id, book_type))


# Devices can push their last sessions to Grimmory after the finish is recorded - don't lock the
# cache until this long after finished_at.
SESSION_CACHE_SETTLE_PERIOD = timedelta(days=1)


# Function Name: _finish_has_settled
# Description: Whether an entry's finish is old enough that no more sessions should arrive for it.
# Parameters:
# - db_connection: Database connection.
# - entry_id (int): Local TBR entry id.
# Returns: True if finished_at is at least SESSION_CACHE_SETTLE_PERIOD ago (bool)
def _finish_has_settled(db_connection, entry_id: int) -> bool:
    entry = get_tbr_entry(db_connection, entry_id)
    finished = parse_instant(entry.finished_at) if entry is not None else None
    if finished is None:
        return False
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - finished >= SESSION_CACHE_SETTLE_PERIOD

# Function Name: _target_status
# Description: The shelf a Grimmory book should put an entry on when importing or upgrading it.
# Parameters:
# - book (dict): Raw Grimmory book payload.
# Returns: "finished", "reading", or None (abandoned books are never imported).
def _target_status(book: dict) -> Optional[str]:
    target = adapter.target_status(book)
    return target if target in ("finished", "reading") else None

# Function Name: _sync_book_metadata
# Description: Refreshes page_count/rating/grimmory_id/format/audiobook progress from Grimmory's
#   own book metadata.
# Parameters:
# - db_connection: Database connection.
# - book_id (int): Local TBR book id.
# - entry_id (int): Local TBR entry id.
# - book (dict): Raw Grimmory book payload.
# Returns: None
def _sync_book_metadata(db_connection, book_id: int, entry_id: int, book: dict) -> None:
    metadata = book.get("metadata") or {}
    # Always overwritten from Grimmory, unlike tbr_entries.started_at.
    set_book_page_count(db_connection, book_id, metadata.get("pageCount"))
    set_tbr_entry_rating(db_connection, entry_id, book.get("personalRating"))
    set_book_grimmory_id(db_connection, book_id, book.get("id"))
    # primaryFile.bookType ("EPUB", "AUDIOBOOK", ...) lets app/stat_tiles.py label tiles correctly.
    primary_file = book.get("primaryFile") or {}
    set_book_format(db_connection, book_id, primary_file.get("bookType"))
    # Grimmory never populates session progress deltas for audiobooks - this comes from its
    # separate progress-update endpoint instead, used as a fallback in app/routes/books.py:api_book_detail.
    audiobook_progress = book.get("audiobookProgress") or {}
    set_tbr_entry_audiobook_progress_percent(db_connection, entry_id, audiobook_progress.get("percentage"))

# Function Name: _apply_status
# Description: Applies a target shelf (finished/reading) to a TBR entry, without downgrading it.
# Parameters:
# - db_connection: Database connection.
# - entry_id (int): Local TBR entry id.
# - current_status (str): The entry's current shelf status.
# - current_started_at (Optional[str]): The entry's current started_at, if any.
# - target_status (str): The shelf Grimmory's readStatus maps onto ("finished" or "reading").
# - book (dict): Raw Grimmory book payload.
# Returns: True if this call is the fresh transition into "finished" (never fires again for this
#   entry afterward, since current_status is already "finished" on every later sync) - the only
#   moment callers can still act on "this specific edition just finished" before that signal is
#   gone for good. False otherwise.
def _apply_status(
    db_connection,
    entry_id: int,
    current_status: str,
    current_started_at: Optional[str],
    target_status: str,
    book: dict,
) -> bool:
    # Never downgrades an already reading/finished entry back toward wanted.
    if target_status == "finished" and current_status != "finished":
        finished_at = adapter.finished_at(book, datetime.now(timezone.utc).isoformat())
        set_tbr_entry_status(db_connection, entry_id, "finished", finished_at)
        return True
    elif target_status == "reading" and current_status in ("wanted", "abandoned"):
        set_tbr_entry_status(db_connection, entry_id, "reading")
        if current_started_at is None:
            # Best-effort "whenever we synced" - only set when absent so a manual correction via
            # POST /tbr/{id}/started is never clobbered. Stores the full instant, not a bare UTC
            # date - truncating here bakes in a UTC-day assumption that reading_calendar/stat_tiles
            # can no longer correct for at read time (see app/dates.py:instant_to_local_date).
            set_tbr_entry_started_at(
                db_connection, entry_id, datetime.now(timezone.utc).isoformat()
            )
    return False

# Function Name: _paired_audiobook_grimmory_id
# Description: Looks up an ebook's paired audiobook edition, if any (its audiobook edition).
# Parameters:
# - db_connection: Database connection.
# - ebook_grimmory_id (int): The ebook's own Grimmory book id.
# Returns: The paired audiobook's Grimmory book id, or None if unpaired.
def _paired_audiobook_grimmory_id(db_connection, ebook_grimmory_id: int) -> Optional[int]:
    linked = get_linked_editions_for_ebook(db_connection, ebook_grimmory_id)
    audiobook_edition = next((le for le in linked if le.format == "AUDIOBOOK"), None)
    return audiobook_edition.edition_grimmory_id if audiobook_edition else None

# Function Name: _push_paired_edition_finished
# Description: Best-effort write-back for the "one book, two Grimmory records" split caused by
#   Grimmory's own broken audiobook/ebook pairing (models.pair_audiobook) - the moment
#   either edition finishes, pushes the OTHER to 100% progress on Grimmory too (which Grimmory
#   itself turns into readStatus=READ + dateFinished - see api.update_book_progress_percent),
#   so they converge together instead of one silently lagging behind. Also imports the pushed
#   edition's own sessions right away - _apply_status's finished guard is entry-level and never
#   fires again for this entry afterward, so this is the only chance to cache them (see
#   get_or_fetch_reading_sessions's docstring).
# Parameters:
# - db_connection: Database connection.
# - base_url (str): Grimmory base URL.
# - access_token (str): Calling user's own Grimmory access token.
# - entry_id (int): Local TBR entry both editions share.
# - other_grimmory_book_id (int): The paired edition's Grimmory book id.
# - other_book_type (str): "EBOOK" or "AUDIOBOOK" - which slot the paired edition fills.
# Returns: None
def _push_paired_edition_finished(
    db_connection,
    base_url: str,
    access_token: str,
    entry_id: int,
    other_grimmory_book_id: int,
    other_book_type: str,
) -> None:

    try:
        other_book = fetch_book(base_url, access_token, other_grimmory_book_id)
        book_file_id = (other_book.get("primaryFile") or {}).get("id")
        if book_file_id is not None:
            update_book_progress_percent(
                base_url, access_token, other_grimmory_book_id, book_file_id, 100.0
            )
        sessions = fetch_reading_sessions_for_book(base_url, access_token, other_grimmory_book_id)
        add_cached_reading_sessions(db_connection, entry_id, other_book_type, sessions)
    except GrimmoryError as exc:
        logger.warning("Paired-edition finish push failed for book %s: %s", other_grimmory_book_id, exc)

# Function Name: _maybe_download_cover
# Description: Fetches and saves a cover for a book, if Grimmory has one.
# Parameters:
# - db_connection: Database connection.
# - base_url (str): Grimmory base URL.
# - access_token (str): Access token to authenticate the request.
# - book_id (int): Local TBR book id.
# - grimmory_book_id: Grimmory's own id for the book, or None.
# - cover_updated_on (Optional[str]): Grimmory's coverUpdatedOn for that cover, stored with it.
# Returns: None
def _maybe_download_cover(
    db_connection, base_url: str, access_token: str, book_id: int, grimmory_book_id,
    cover_updated_on: Optional[str] = None,
) -> None:
    if grimmory_book_id is None:
        return
    # Best-effort - failures are already swallowed inside fetch_book_cover, this never raises.
    result = fetch_book_cover(base_url, access_token, grimmory_book_id)
    if result is None:
        return
    content, content_type = result
    ext = COVER_CONTENT_TYPE_EXT.get(content_type.split(";")[0].strip(), "jpg")
    path = os.path.join(covers_dir(), f"{book_id}.{ext}")
    with open(path, "wb") as cover_file:
        cover_file.write(content)
    # The version query makes browsers fetch a replaced cover instead of their cached copy.
    version = "".join(ch for ch in cover_updated_on if ch.isdigit()) if cover_updated_on else ""
    cover_url = f"/covers/{book_id}.{ext}" + (f"?v={version}" if version else "")
    set_book_cover_url(db_connection, book_id, cover_url, cover_updated_on)

# Function Name: download_cover_for_book
# Description: Logs in with the read-only service account and downloads one book's cover -
#   backfills right away when a book is added from an "already in your library" search result.
# Parameters:
# - db_connection: Database connection.
# - book_id (int): Local book id.
# - grimmory_book_id (int): Grimmory's own id for the book.
# Returns: None
def download_cover_for_book(db_connection, book_id: int, grimmory_book_id: int) -> None:
    config = _config(db_connection)
    if config is None:
        return
    base_url, username, password = config
    access_token = _login_service_account(base_url, username, password)
    if access_token is None:
        return
    _maybe_download_cover(db_connection, base_url, access_token, book_id, grimmory_book_id)

# Function Name: download_cover_for_book_now
# Description: Runs download_cover_for_book with its own connection - safe as a FastAPI background
#   task, which outlives the request's own connection.
# Parameters:
# - book_id (int): Local book id.
# - grimmory_book_id (int): Grimmory's own id for the book.
# Returns: None
def download_cover_for_book_now(book_id: int, grimmory_book_id: int) -> None:
    db_connection = get_connection()
    try:
        download_cover_for_book(db_connection, book_id, grimmory_book_id)
    finally:
        db_connection.close()

# Function Name: _ensure_shelf
# Description: Resolves a user's shelf id, lazily get-or-creating it in Grimmory by name the first
#   time and persisting it thereafter. Shared by _ensure_want_to_read_shelf and
#   _ensure_sync_to_device_shelf (issue #19), which differ only in which shelf-id field/default
#   name/setter they use.
# Parameters:
# - db_connection: Database connection.
# - user (User): The user whose shelf id to resolve.
# - base_url (str): Grimmory base URL.
# - access_token (str): The user's own access token.
# - current_id (Optional[int]): The already-resolved shelf id, if any (short-circuits if set).
# - default_name (str): Shelf name to get-or-create when not yet resolved.
# - setter (Callable[[db_connection, int, int], None]): Persists the resolved shelf id for user.id.
# Returns: Grimmory shelf id (int)
def _ensure_shelf(
    db_connection,
    user,
    base_url: str,
    access_token: str,
    *,
    current_id: Optional[int],
    default_name: str,
    setter,
) -> int:
    if current_id is not None:
        return current_id

    own_id = get_own_grimmory_user_id(base_url, access_token)
    shelf_id = get_or_create_shelf_by_name(base_url, access_token, own_id, default_name)
    setter(db_connection, user.id, shelf_id)
    return shelf_id

# Function Name: _ensure_want_to_read_shelf
# Description: Resolves this user's Want to Read shelf id (see _ensure_shelf), mutating user in
#   place on first resolution.
# Parameters:
# - db_connection: Database connection.
# - user (User): The user whose shelf id to resolve (mutated in place on first resolution).
# - base_url (str): Grimmory base URL.
# - access_token (str): The user's own access token.
# Returns: Grimmory shelf id (int)
def _ensure_want_to_read_shelf(db_connection, user, base_url: str, access_token: str) -> int:
    shelf_id = _ensure_shelf(
        db_connection,
        user,
        base_url,
        access_token,
        current_id=user.want_to_read_shelf_id,
        default_name=DEFAULT_WANT_TO_READ_SHELF_NAME,
        setter=set_want_to_read_shelf_id,
    )
    user.want_to_read_shelf_id = shelf_id
    return shelf_id

# Function Name: _ensure_sync_to_device_shelf
# Description: Resolves this user's Sync to Device shelf id (see _ensure_shelf), mutating user in
#   place on first resolution.
# Parameters:
# - db_connection: Database connection.
# - user (User): The user whose shelf id to resolve (mutated in place on first resolution).
# - base_url (str): Grimmory base URL.
# - access_token (str): The user's own access token.
# Returns: Grimmory shelf id (int)
def _ensure_sync_to_device_shelf(db_connection, user, base_url: str, access_token: str) -> int:
    shelf_id = _ensure_shelf(
        db_connection,
        user,
        base_url,
        access_token,
        current_id=user.sync_to_device_shelf_id,
        default_name=DEFAULT_SYNC_TO_DEVICE_SHELF_NAME,
        setter=set_sync_to_device_shelf_id,
    )
    user.sync_to_device_shelf_id = shelf_id
    return shelf_id

# Function Name: _dedupe_by_grimmory_id
# Description: Keeps only the first occurrence of each Grimmory book id - Grimmory's own book
#   list has been observed to repeat an id within one response (issue #22), and an un-deduped
#   repeat reads as "unmatched" to Pass 2, minting a duplicate local book.
# Parameters:
# - books (list[dict]): Raw Grimmory book payloads, as returned by fetch_user_books.
# Returns: The same payloads with repeat ids removed, order preserved.
def _dedupe_by_grimmory_id(books: list[dict]) -> list[dict]:
    seen: set[int] = set()
    deduped = []
    for book in books:
        book_id = book.get("id")
        if book_id is not None:
            if book_id in seen:
                continue
            seen.add(book_id)
        deduped.append(book)
    return deduped

# Function Name: sync_user_reading_status
# Description: Reflects a user's own Grimmory reading status onto their TBR shelves.
# Parameters:
# - db_connection: Database connection.
# - user_id (int): Local user id.
# - base_url (str): Grimmory base URL.
# - access_token (str): The user's own access token.
# Returns: None
def sync_user_reading_status(
    db_connection, user_id: int, base_url: str, access_token: str
) -> None:
    # Best-effort - a failed Grimmory call must not block login or the on-demand sync.
    user = get_user(db_connection, user_id)
    if user is None:
        # Deleted mid-sync - surface the exception type callers expect, not an AttributeError.
        raise GrimmoryError(f"No such user_id={user_id}")
    raw_books = _dedupe_by_grimmory_id(fetch_user_books(base_url, access_token))
    books = raw_books
    if not AUDIOBOOKS_ENABLED:
        books = [book for book in books if not _is_audiobook(book)]
    catalog = [_book_to_catalog_entry(book) for book in books]

    # Grimmory's book id, once known, is a fully reliable match key - unlike title/isbn/author,
    # which can drift between syncs and silently fail the fuzzy matcher below.
    books_by_grimmory_id: dict[int, int] = {}
    for i, book in enumerate(books):
        book_id = book.get("id")
        if book_id is not None:
            books_by_grimmory_id.setdefault(book_id, i)

    matched_indices: set[int] = set()

    # Pass 1: match Grimmory books against existing tbr_entries, by grimmory_book_id when known
    # (avoids re-adding a tracked book as a duplicate if its metadata drifts - see issue #22),
    # else fuzzy ISBN/title/author. Updates status/finished_at and downloads a missing cover.
    for entry in list_tbr_entries_with_books(db_connection, user_id):
        if not AUDIOBOOKS_ENABLED and entry.book.format == "AUDIOBOOK":
            # Was tracked from an earlier sync, before audiobook support was switched off - drop it
            # now rather than leaving a stale entry with no further updates.
            remove_tbr_entry(db_connection, entry.id)
            continue
        idx = None
        if entry.book.grimmory_book_id is not None:
            idx = books_by_grimmory_id.get(entry.book.grimmory_book_id)
        if idx is None:
            match = find_catalog_match(entry.book.title, entry.book.isbn, entry.book.author, catalog)
            if match is None:
                continue
            idx = next(i for i, catalog_entry in enumerate(catalog) if catalog_entry is match)
        matched_indices.add(idx)
        book = books[idx]
        # Abandoned in Grimmory: moves to the Abandoned shelf, keeping its sessions and dates.
        if entry.status == "reading" and adapter.target_status(book) == "abandoned":
            # finished_at holds when it was abandoned: the end of its calendar span.
            set_tbr_entry_status(
                db_connection, entry.id, "abandoned", datetime.now(timezone.utc).isoformat()
            )
        _sync_book_metadata(db_connection, entry.book.id, entry.id, book)
        target = _target_status(book)
        if target is not None:
            just_finished = _apply_status(
                db_connection, entry.id, entry.status, entry.started_at, target, book
            )
            if just_finished and book.get("id") is not None:
                paired_id = _paired_audiobook_grimmory_id(db_connection, book["id"])
                if paired_id is not None:
                    _push_paired_edition_finished(
                        db_connection, base_url, access_token, entry.id, paired_id, "AUDIOBOOK"
                    )
        if not _has_local_cover(entry.book.cover_url):
            _maybe_download_cover(
                db_connection, base_url, access_token, entry.book.id, book.get("id")
            )

    # Pass 2: any unmatched Grimmory books are added to the user's TBR, with status/started_at
    for i, book in enumerate(books):
        if i in matched_indices:
            continue
        target = _target_status(book)
        if target is None:
            continue
        catalog_entry = catalog[i]
        if not catalog_entry.title:
            continue
        new_book = get_or_create_book_for_catalog_entry(db_connection, catalog_entry)

        new_entry = add_tbr_entry(db_connection, user_id, new_book.id)
        just_finished = _apply_status(
            db_connection, new_entry.id, new_entry.status, new_entry.started_at, target, book
        )
        if just_finished and book.get("id") is not None:
            paired_id = _paired_audiobook_grimmory_id(db_connection, book["id"])
            if paired_id is not None:
                _push_paired_edition_finished(
                    db_connection, base_url, access_token, new_entry.id, paired_id, "AUDIOBOOK"
                )
        _sync_book_metadata(db_connection, new_book.id, new_entry.id, book)
        _maybe_download_cover(db_connection, base_url, access_token, new_book.id, book.get("id"))

    # Pass 2b: paired audiobooks (models.get_audiobook_pairings) push status onto their paired
    # ebook's entry, never as their own trackable book. Runs after Pass 1/2 so the ebook's status
    # wins ties; _apply_status never downgrades, so audiobooks only ever advance the entry.
    pairings = get_audiobook_pairings(db_connection)
    paired_audiobooks = [b for b in raw_books if _is_audiobook(b) and b.get("id") in pairings]
    if paired_audiobooks:
        entries_by_ebook_grimmory_id = {
            e.book.grimmory_book_id: e
            for e in list_tbr_entries_with_books(db_connection, user_id)
            if e.book.grimmory_book_id is not None
        }
        for audiobook_book in paired_audiobooks:
            target = _target_status(audiobook_book)
            if target is None:
                continue  # unread/paused/abandoned on the audiobook side - no effect, by design
            ebook_grimmory_id = pairings[audiobook_book["id"]]
            entry = entries_by_ebook_grimmory_id.get(ebook_grimmory_id)
            if entry is not None:
                just_finished = _apply_status(
                    db_connection, entry.id, entry.status, entry.started_at, target, audiobook_book
                )
                if just_finished:
                    _push_paired_edition_finished(
                        db_connection, base_url, access_token, entry.id, ebook_grimmory_id, "EBOOK"
                    )
                audiobook_progress = audiobook_book.get("audiobookProgress") or {}
                set_tbr_entry_audiobook_progress_percent(
                    db_connection, entry.id, audiobook_progress.get("percentage")
                )
                continue
            ebook_idx = books_by_grimmory_id.get(ebook_grimmory_id)
            if ebook_idx is None:
                continue  # ebook isn't in this user's own Grimmory book list at all
            catalog_entry = catalog[ebook_idx]
            if not catalog_entry.title:
                continue
            new_book = get_or_create_book_for_catalog_entry(db_connection, catalog_entry)
            new_entry = add_tbr_entry(db_connection, user_id, new_book.id)
            just_finished = _apply_status(
                db_connection, new_entry.id, new_entry.status, new_entry.started_at, target, audiobook_book
            )
            if just_finished:
                _push_paired_edition_finished(
                    db_connection, base_url, access_token, new_entry.id, ebook_grimmory_id, "EBOOK"
                )
            # _sync_book_metadata writes audiobook_progress_percent=None for a plain ebook dict, so
            # the real value below must be set after this call or it gets clobbered back to None.
            _sync_book_metadata(db_connection, new_book.id, new_entry.id, books[ebook_idx])
            audiobook_progress = audiobook_book.get("audiobookProgress") or {}
            set_tbr_entry_audiobook_progress_percent(
                db_connection, new_entry.id, audiobook_progress.get("percentage")
            )
            _maybe_download_cover(
                db_connection, base_url, access_token, new_book.id, books[ebook_idx].get("id")
            )

    # Pass 3: Want to Read shelf (always on) - pulls in any unknown Grimmory-shelf book (additive
    # only), then re-diffs desired vs. current membership every sync as a standing invariant.
    want_shelf_id = _ensure_want_to_read_shelf(db_connection, user, base_url, access_token)
    shelf_books = fetch_shelf_books(base_url, access_token, want_shelf_id)
    if not AUDIOBOOKS_ENABLED:
        shelf_books = [book for book in shelf_books if not _is_audiobook(book)]
    entries = list_tbr_entries_with_books(db_connection, user_id)
    known_grimmory_ids = {
        entry.book.grimmory_book_id for entry in entries if entry.book.grimmory_book_id is not None
    }
    for book in shelf_books:
        grimmory_id = book.get("id")
        if grimmory_id is None or grimmory_id in known_grimmory_ids:
            continue
        catalog_entry = _book_to_catalog_entry(book)
        if not catalog_entry.title:
            continue
        new_book = get_or_create_book_for_catalog_entry(db_connection, catalog_entry)
        new_entry = add_tbr_entry(db_connection, user_id, new_book.id, status="wanted")
        _sync_book_metadata(db_connection, new_book.id, new_entry.id, book)
        _maybe_download_cover(db_connection, base_url, access_token, new_book.id, grimmory_id)
        known_grimmory_ids.add(grimmory_id)

    # Re-fetch to pick up this pass's own inserts above before computing the diff.
    entries = list_tbr_entries_with_books(db_connection, user_id)
    desired_want = {
        entry.book.grimmory_book_id
        for entry in entries
        if entry.status == "wanted" and entry.book.grimmory_book_id is not None
    }
    current_want = {book["id"] for book in shelf_books if book.get("id") is not None}
    to_assign = desired_want - current_want
    to_unassign = current_want - desired_want
    if to_assign:
        assign_book_shelves(base_url, access_token, to_assign, shelves_to_assign={want_shelf_id})
    if to_unassign:
        assign_book_shelves(
            base_url, access_token, to_unassign, shelves_to_unassign={want_shelf_id}
        )

    # Pass 4: Sync to Device shelf (opt-in) - strictly additive, feeds the external KOReader
    # plugin. Never unassigned, even across a status change or delete.
    if user.sync_to_device_enabled:
        device_shelf_id = _ensure_sync_to_device_shelf(db_connection, user, base_url, access_token)
        device_ids = {
            entry.book.grimmory_book_id
            for entry in entries
            if entry.book.grimmory_book_id is not None
        }
        if device_ids:
            assign_book_shelves(
                base_url, access_token, device_ids, shelves_to_assign={device_shelf_id}
            )

    # Pass 5: sessions and the values derived from them, so pages only read storage. A settled
    # finished book's sessions are final and cost no call.
    for entry in entries:
        if entry.status != "wanted":
            refresh_entry_sessions(db_connection, entry, base_url, access_token)

# Function Name: check_ownership
# Description: Checks whether a given TBR book appears to already be in the library catalog.
# Parameters:
# - title (str): TBR book title.
# - isbn (Optional[str]): TBR book ISBN, if known.
# - author (Optional[str]): TBR book author, if known.
# - catalog (list[LibraryCatalogEntry]): Catalog entries to search.
# Returns: True if a matching catalog entry is found, False otherwise.
def check_ownership(
    title: str, isbn: Optional[str], author: Optional[str], catalog: list[LibraryCatalogEntry]
) -> bool:
    return find_catalog_match(title, isbn, author, catalog) is not None

# Function Name: sync_catalog
# Description: Fetches the current Grimmory catalog and replaces the local cache.
# Parameters:
# - db_connection: Database connection.
# Returns: None
def sync_catalog(db_connection) -> None:
    try:
        entries = fetch_catalog(db_connection)
    except GrimmoryError as exc:
        # On failure, records the error but leaves the last-good cached catalog in place.
        set_library_sync_state(db_connection, last_error=str(exc))
        raise

    replace_library_catalog(db_connection, entries)
    set_library_sync_state(
        db_connection, last_synced_at=datetime.now(timezone.utc).isoformat(), last_error=None
    )

# Function Name: sync_catalog_now
# Description: Syncs the Grimmory catalog using a fresh, self-contained database connection.
# Parameters: None
# Returns: None
def sync_catalog_now() -> None:
    db_connection = get_connection()
    try:
        sync_catalog(db_connection)
    finally:
        db_connection.close()

# Function Name: _sync_all_user_reading_status
# Description: Runs the reading-status sync for every local user with a stored Grimmory session.
# Parameters:
# - db_connection: Database connection.
# Returns: None
def _sync_all_user_reading_status(db_connection) -> None:

    base_url = configured_base_url()
    if not base_url:
        return
    for user in list_users(db_connection):
        if not user.grimmory_refresh_token:
            continue
        access_token = grimmory_auth.get_valid_access_token(db_connection, user)
        if access_token is None:
            continue
        try:
            sync_user_reading_status(db_connection, user.id, base_url, access_token)
        except GrimmoryError as exc:
            # One user's failure never blocks the others.
            logger.exception("Background reading-status sync failed for user_id=%s", user.id)

# Function Name: _run_sync_cycle
# Description: Runs one sync cycle (per-user reading status, plus catalog sync if configured).
# Parameters: None
# Returns: Seconds to sleep before the next cycle (int)
def _run_sync_cycle() -> int:
    db_connection = get_connection()
    try:
        _sync_all_user_reading_status(db_connection)
        rebuild_all_ledgers(db_connection)
        if not is_configured(db_connection):
            return POLL_INTERVAL_WHEN_UNCONFIGURED_SECONDS
        try:
            sync_catalog(db_connection)
        except GrimmoryError:
            logger.exception("Grimmory catalog sync failed")
        return _sync_interval_seconds(db_connection)
    finally:
        db_connection.close()

# Function Name: rebuild_all_ledgers
# Description: Recomputes every entry from storage (local only), so users whose Grimmory login
#   lapsed still get ledgers.
# Parameters:
# - db_connection: Database connection.
# Returns: None
def rebuild_user_ledgers(db_connection, user_id: int) -> None:
    for entry in list_tbr_entries_with_books(db_connection, user_id):
        recompute_entry(db_connection, entry.id, entry)


def rebuild_all_ledgers(db_connection) -> None:
    for user in list_users(db_connection):
        rebuild_user_ledgers(db_connection, user.id)

# Function Name: run_periodic_sync
# Description: Runs continuously for the app's lifetime, syncing then sleeping between cycles.
# Parameters: None
# Returns: None
async def run_periodic_sync() -> None:
    while True:
        interval = await asyncio.to_thread(_run_sync_cycle)
        await asyncio.sleep(interval)
