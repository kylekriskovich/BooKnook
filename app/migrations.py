"""Versioned SQLite schema migrations, tracked with PRAGMA user_version."""

from __future__ import annotations

import glob
import logging
import os
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# Automatic pre-migration backups kept per backup folder; manual backups are never pruned.
AUTO_BACKUPS_KEPT = 5

# Schema as of the switch to versioned migrations (migration 1). Frozen: change the schema by
# appending a migration to MIGRATIONS, never by editing this.
BASELINE_SCHEMA_SQL = """
-- name is the user's Grimmory username; rows are created lazily on first login (grimmory_auth.py),
-- not seeded. view_preference/calendar_view_preference are independent 'spine'|'cover' /
-- 'grid'|'list' toggles for the home screen and the Reading Calendar respectively.
-- onboarded tracks the first-login goal-setting prompt (/onboarding).
-- grimmory_refresh_token is this user's rotating Grimmory refresh token (grimmory_auth.py:
-- get_valid_access_token); cleared to NULL on a rejected refresh, so its presence means "believed
-- valid," not "guaranteed valid." spice_level (0-5) is the user's chili-pepper content-rating ceiling.
-- want_to_read_shelf_id / sync_to_device_shelf_id are Grimmory's own numeric shelf ids (not local
-- foreign keys) backing the "Want to Read" mirror and the opt-in "Sync to Device" KOReader shelf
-- (see library_check.py's sync_user_reading_status); NULL until resolved.
-- sync_to_device_enabled is the opt-in flag for that second shelf (default off); its shelf id is
-- kept even while disabled so re-enabling doesn't need to re-resolve it.
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    view_preference TEXT NOT NULL DEFAULT 'spine',
    onboarded INTEGER NOT NULL DEFAULT 0,
    grimmory_refresh_token TEXT,
    spice_level INTEGER NOT NULL DEFAULT 0,
    calendar_view_preference TEXT NOT NULL DEFAULT 'grid',
    want_to_read_shelf_id INTEGER,
    sync_to_device_enabled INTEGER NOT NULL DEFAULT 0,
    sync_to_device_shelf_id INTEGER
);

-- page_count / grimmory_book_id / cover_color / format are always overwritten from Grimmory on
-- sync, never user-editable. grimmory_book_id is needed to fetch this book's reading sessions by
-- Grimmory's id (stat_tiles.py); NULL until matched (library_check.py:_sync_book_metadata).
-- cover_color is a sampled "#rrggbb" average used for Reading Calendar bars/swatches
-- (cover_color.py:ensure_cover_color); NULL until first computed, or forever if the cover can't be
-- decoded (callers fall back to a palette). format is Grimmory's primaryFile.bookType
-- ("EPUB"/"AUDIOBOOK"/...), used to label session tiles by media type.
-- manual_match_grimmory_id is an admin override (POST /api/admin/books/{id}/match) that takes
-- priority over the fuzzy matcher in library_check.resolve_catalog_match; stores
-- library_catalog.grimmory_id (stable across catalog rebuilds), never library_catalog.id (that
-- table is rebuilt from scratch on every sync). NULL means no override.
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    author TEXT,
    isbn TEXT UNIQUE,
    cover_url TEXT,
    published_date TEXT,
    page_count INTEGER,
    grimmory_book_id INTEGER,
    cover_color TEXT,
    manual_match_grimmory_id INTEGER,
    format TEXT
);

-- status is 'wanted'|'reading'|'finished', driven by the Grimmory sync
-- (library_check.sync_user_reading_status) or set directly when adding a book onto a shelf.
-- finished_at comes from Grimmory's dateFinished (falls back to sync time), buckets the "Finished
-- in {year}" shelf, and is user-editable (POST /tbr/{id}/dates) — edits are best-effort pushed
-- back to Grimmory (grimmory_auth.py:update_book_finished_date).
-- started_at is a local-only YYYY-MM-DD date (Grimmory has no such field): auto-set on first
-- 'reading', refined from the first real session once one exists, and directly user-editable.
-- started_at_manual marks a real user edit so it's never auto-overwritten, distinguishing it from
-- an auto-guess. rating mirrors Grimmory's personalRating; always overwritten, not user-editable.
-- sort_order is the user's manual ordering, meaningful only for status='wanted' (reading/finished
-- order by added_at/finished_at instead); NULL until backfilled, never NULL afterward for a live
-- wanted entry. audiobook_progress_percent mirrors Grimmory's Book.audiobookProgress.percentage —
-- a fallback used when session data is empty, since Grimmory never populates session progress
-- deltas for audiobooks. owns_physical is per-user (never sourced from Grimmory's own physical
-- tag, which is catalog-wide across every account — confirmed empirically), set via
-- POST /tbr/{id}/physical. physical_page_count is this printing's own page count, separate from
-- books.page_count; editing it reshapes past physical sessions' computed percentages, an accepted
-- tradeoff (stat_tiles.physical_session_to_grimmory_shape). reading_progress_percent is the
-- unified high-water-mark progress (ebook sessions + physical + audiobook fallback, see
-- main._unified_progress_and_estimated_page) — persisted only when GET /api/book/{id} computes it
-- live, so it's a fast no-extra-query read for the wanted-queue's reading head start
-- (stat_tiles._reading_head_start_days) but can go stale until that book's detail page is next
-- viewed; NULL until first computed, or once an entry leaves "reading" status.
CREATE TABLE IF NOT EXISTS tbr_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    book_id INTEGER NOT NULL REFERENCES books(id),
    status TEXT NOT NULL DEFAULT 'wanted',
    added_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    started_at TEXT,
    started_at_manual INTEGER NOT NULL DEFAULT 0,
    rating INTEGER,
    sort_order INTEGER,
    audiobook_progress_percent REAL,
    owns_physical INTEGER NOT NULL DEFAULT 0,
    physical_page_count INTEGER,
    reading_progress_percent REAL,
    UNIQUE(user_id, book_id)
);

-- Manually-logged physical reading sessions (DESIGN-multi-edition-refactor.md Decisions 7-9),
-- keyed by start_page/end_page rather than a percentage. Converted to a Grimmory-shaped session
-- dict at read time using tbr_entries.physical_page_count (stat_tiles.py:
-- physical_session_to_grimmory_shape), so an edit to either never needs a separate recompute step.
-- Entry-id-keyed (per-user), unlike linked_editions below — physical ownership isn't a catalog fact.
CREATE TABLE IF NOT EXISTS physical_reading_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL REFERENCES tbr_entries(id) ON DELETE CASCADE,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    start_page INTEGER NOT NULL,
    end_page INTEGER NOT NULL
);

-- Local cache of the Grimmory catalog, refreshed by app.library_check.
-- format mirrors books.format — lets the admin "In library" list split off audiobooks without a
-- per-book lookup.
CREATE TABLE IF NOT EXISTS library_catalog (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    isbn13 TEXT,
    isbn10 TEXT,
    authors TEXT,
    published_date TEXT,
    grimmory_id INTEGER,
    format TEXT
);

-- Manual admin-asserted pairing between an audiobook and its ebook counterpart, both left as
-- separate Grimmory books (see AUDIOBOOKS_ENABLED in library_check.py). Bookkeeping for the admin
-- UI only — reading status/stats still come only from the ebook's own Grimmory data. Keyed by
-- Grimmory's own catalog ids (stable across catalog rebuilds), never library_catalog.id.
-- DEPRECATED as of DESIGN-multi-edition-refactor.md Phase 1, superseded by linked_editions below.
-- Kept dual-written to (main.py:api_admin_pair_audiobook) only for the Phase 1-3 transition window.
CREATE TABLE IF NOT EXISTS audiobook_pairings (
    audiobook_grimmory_id INTEGER PRIMARY KEY,
    ebook_grimmory_id INTEGER NOT NULL
);

-- Generalized replacement for audiobook_pairings — one row per non-ebook "linked edition" of a
-- book (audiobook today, physical planned). Catalog-id-keyed like audiobook_pairings was, not
-- local book_id-keyed, since an admin can pair an edition before any user has shelved the book.
-- edition_grimmory_id is this edition's own catalog id (PRIMARY KEY, one ebook per edition).
-- ebook_grimmory_id is the anchor it's linked to; format distinguishes the edition kind
-- ('AUDIOBOOK' today). UNIQUE(ebook_grimmory_id, format) caps it at one linked edition of a given
-- format per ebook. Physical ownership does NOT live here — see tbr_entries.owns_physical instead,
-- since it's a per-user fact, not a catalog one.
CREATE TABLE IF NOT EXISTS linked_editions (
    edition_grimmory_id INTEGER PRIMARY KEY,
    ebook_grimmory_id INTEGER NOT NULL,
    format TEXT NOT NULL,
    UNIQUE(ebook_grimmory_id, format)
);

-- Single-row table tracking the last catalog sync attempt.
CREATE TABLE IF NOT EXISTS library_sync_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_synced_at TEXT,
    last_error TEXT
);

-- Single-row table holding the Grimmory connection settings, editable from /admin/settings.
CREATE TABLE IF NOT EXISTS library_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    base_url TEXT,
    username TEXT,
    password TEXT,
    sync_interval_minutes INTEGER NOT NULL DEFAULT 60
);

-- Single-row table holding book-search provider settings, editable from /admin/settings.
-- Separate from library_settings — this is about metadata search when adding a book, not the
-- library cross-check sync.
CREATE TABLE IF NOT EXISTS search_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    hardcover_api_key TEXT
);

-- Single-row table holding a second, *admin-privileged* Grimmory account, editable from
-- /admin/settings — separate from library_settings' dedicated read-only sync account. Used by
-- app/grimmory_auth.py for the handful of actions that need Grimmory admin rights on a user's
-- behalf (managing content restrictions for the spice scale) — never persisted as a token, only
-- this username/password, and a fresh admin login happens on every call (see
-- app/grimmory_auth.py).
CREATE TABLE IF NOT EXISTS grimmory_admin_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT,
    password TEXT
);

-- One row per (user, timeframe). v1 only ever creates 'year' rows (see SPEC.md > Goals — month/
-- week are a deferred follow-up); target_count is edited in place, since progress is computed
-- live from tbr_entries.finished_at rather than stored on the goal.
CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    timeframe TEXT NOT NULL DEFAULT 'year',
    target_count INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(user_id, timeframe)
);

-- Local mirror of a book's Grimmory reading sessions (app.library_check.
-- get_or_fetch_reading_sessions), so a "finished" entry never needs to re-fetch/re-page its whole
-- session history on every book/stats page load. book_type is 'EBOOK'|'AUDIOBOOK' - which of the
-- entry's linked editions this session belongs to, since both share one entry_id (paired
-- audiobooks push status onto their ebook's entry, never their own). grimmory_session_id is
-- Grimmory's own session id, used to dedupe on import - never re-inserted once seen, so a
-- resync can't silently resurrect a tombstoned row. deleted_at is a soft-delete: Grimmory has no
-- API to edit/delete a session (confirmed empirically - bad sessions have needed direct DB
-- surgery on Grimmory's own database in the past), so BooKnook can only exclude a bad session
-- locally, never fix it upstream; NULL means active. Sessions are otherwise immutable once
-- imported - Grimmory has no edit endpoint either, so existing rows are never updated, only added.
CREATE TABLE IF NOT EXISTS cached_reading_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL REFERENCES tbr_entries(id) ON DELETE CASCADE,
    grimmory_session_id INTEGER NOT NULL,
    book_type TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT,
    duration_seconds INTEGER,
    end_progress REAL,
    progress_delta REAL,
    deleted_at TEXT,
    UNIQUE(entry_id, grimmory_session_id, book_type)
);

-- Marks an entry's cached sessions (per book_type) as complete for the finish recorded in
-- finished_at - a re-read or edited finish date no longer matches, so it re-fetches once.
CREATE TABLE IF NOT EXISTS final_session_caches (
    entry_id INTEGER NOT NULL REFERENCES tbr_entries(id) ON DELETE CASCADE,
    book_type TEXT NOT NULL,
    finished_at TEXT,
    PRIMARY KEY (entry_id, book_type)
);
"""


def _add_column_if_missing(conn: sqlite3.Connection, alter_sql: str) -> None:
    try:
        conn.execute(alter_sql)
    except sqlite3.OperationalError:
        pass  # column already exists


def _m001_baseline(db_connection: sqlite3.Connection) -> None:
    db_connection.executescript(BASELINE_SCHEMA_SQL)
    # Brings any pre-versioning database up to the same shape a fresh one gets.
    _add_column_if_missing(db_connection, "ALTER TABLE users ADD COLUMN view_preference TEXT NOT NULL DEFAULT 'spine'")
    _add_column_if_missing(db_connection, "ALTER TABLE books ADD COLUMN published_date TEXT")
    _add_column_if_missing(db_connection, "ALTER TABLE library_catalog ADD COLUMN published_date TEXT")
    _add_column_if_missing(db_connection, "ALTER TABLE users ADD COLUMN onboarded INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(db_connection, "ALTER TABLE tbr_entries ADD COLUMN finished_at TEXT")
    _add_column_if_missing(db_connection, "ALTER TABLE tbr_entries ADD COLUMN started_at TEXT")
    _add_column_if_missing(db_connection, "ALTER TABLE books ADD COLUMN page_count INTEGER")
    _add_column_if_missing(db_connection, "ALTER TABLE tbr_entries ADD COLUMN rating INTEGER")
    _add_column_if_missing(db_connection, "ALTER TABLE users ADD COLUMN grimmory_refresh_token TEXT")
    _add_column_if_missing(db_connection, "ALTER TABLE users ADD COLUMN spice_level INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(db_connection, "ALTER TABLE books ADD COLUMN grimmory_book_id INTEGER")
    _add_column_if_missing(
        db_connection, "ALTER TABLE tbr_entries ADD COLUMN started_at_manual INTEGER NOT NULL DEFAULT 0"
    )
    _add_column_if_missing(
        db_connection, "ALTER TABLE users ADD COLUMN calendar_view_preference TEXT NOT NULL DEFAULT 'grid'"
    )
    _add_column_if_missing(db_connection, "ALTER TABLE books ADD COLUMN cover_color TEXT")
    _add_column_if_missing(db_connection, "ALTER TABLE library_catalog ADD COLUMN grimmory_id INTEGER")
    _add_column_if_missing(db_connection, "ALTER TABLE users ADD COLUMN want_to_read_shelf_id INTEGER")
    _add_column_if_missing(
        db_connection, "ALTER TABLE users ADD COLUMN sync_to_device_enabled INTEGER NOT NULL DEFAULT 0"
    )
    _add_column_if_missing(db_connection, "ALTER TABLE users ADD COLUMN sync_to_device_shelf_id INTEGER")
    # KOReader self-service sync removed 2026-07-29. A DB that already dropped these columns
    # raises "no such column" here, not OperationalError, so that's caught too.
    for column in ("koreader_username", "koreader_sync_enabled"):
        try:
            db_connection.execute(f"ALTER TABLE users DROP COLUMN {column}")
        except sqlite3.OperationalError:
            pass  # already dropped, or never existed on a fresh database
    _add_column_if_missing(db_connection, "ALTER TABLE tbr_entries ADD COLUMN sort_order INTEGER")
    _add_column_if_missing(db_connection, "ALTER TABLE books ADD COLUMN manual_match_grimmory_id INTEGER")
    _add_column_if_missing(db_connection, "ALTER TABLE tbr_entries ADD COLUMN audiobook_progress_percent REAL")
    _add_column_if_missing(db_connection, "ALTER TABLE books ADD COLUMN format TEXT")
    _add_column_if_missing(db_connection, "ALTER TABLE library_catalog ADD COLUMN format TEXT")
    _add_column_if_missing(
        db_connection, "ALTER TABLE tbr_entries ADD COLUMN owns_physical INTEGER NOT NULL DEFAULT 0"
    )
    _add_column_if_missing(db_connection, "ALTER TABLE tbr_entries ADD COLUMN physical_page_count INTEGER")
    _add_column_if_missing(db_connection, "ALTER TABLE tbr_entries ADD COLUMN reading_progress_percent REAL")
    # Backfill linked_editions from audiobook_pairings; INSERT OR IGNORE keeps dual-written rows.
    db_connection.execute(
        """
        INSERT OR IGNORE INTO linked_editions (edition_grimmory_id, ebook_grimmory_id, format)
        SELECT audiobook_grimmory_id, ebook_grimmory_id, 'AUDIOBOOK' FROM audiobook_pairings
        """
    )
    # A legacy row that collided with the UNIQUE(ebook_grimmory_id, format) constraint above (an
    # ebook with two audiobooks already paired to it) got silently dropped from linked_editions -
    # remove it here too so both tables agree on the one pairing that survived.
    db_connection.execute(
        """
        DELETE FROM audiobook_pairings
        WHERE audiobook_grimmory_id NOT IN (
            SELECT edition_grimmory_id FROM linked_editions WHERE format = 'AUDIOBOOK'
        )
        """
    )
    # One-time backfill for wanted entries that predate sort_order, preserving today's added_at
    # order. Only touches NULL rows.
    db_connection.execute(
        """
        UPDATE tbr_entries
        SET sort_order = ranked.rn
        FROM (
            SELECT id, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY added_at DESC) - 1 AS rn
            FROM tbr_entries
            WHERE status = 'wanted' AND sort_order IS NULL
        ) AS ranked
        WHERE tbr_entries.id = ranked.id
        """
    )


def _m002_goals_per_year(db_connection: sqlite3.Connection) -> None:
    # One goal per (user, year) so past years are kept; existing goals belong to the year they were set.
    db_connection.executescript(
        """
        CREATE TABLE goals_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            year INTEGER NOT NULL,
            target_count INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(user_id, year)
        );
        INSERT INTO goals_new (id, user_id, year, target_count, created_at)
            SELECT id, user_id, CAST(strftime('%Y', created_at) AS INTEGER), target_count, created_at
            FROM goals WHERE timeframe = 'year';
        DROP TABLE goals;
        ALTER TABLE goals_new RENAME TO goals;
        """
    )


def _m003_settings_and_one_service_account(db_connection: sqlite3.Connection) -> None:
    # One key/value table replaces four single-row config tables, and one Grimmory service account
    # replaces the separate sync and admin accounts: the admin one when set, since it can do both.
    db_connection.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")

    def row(sql: str):
        return db_connection.execute(sql).fetchone() or (None, None, None)

    admin_user, admin_password = row("SELECT username, password FROM grimmory_admin_settings WHERE id = 1")[:2]
    sync_user, sync_password, interval = row(
        "SELECT username, password, sync_interval_minutes FROM library_settings WHERE id = 1"
    )
    username, password = (admin_user, admin_password) if admin_user and admin_password else (sync_user, sync_password)
    synced_at, sync_error = row("SELECT last_synced_at, last_error FROM library_sync_state WHERE id = 1")[:2]
    (hardcover_key,) = row("SELECT hardcover_api_key FROM search_settings WHERE id = 1")[:1]
    values = {
        "service_account.username": username,
        "service_account.password": password,
        "catalog_sync.interval_minutes": None if interval is None else str(interval),
        "catalog_sync.last_synced_at": synced_at,
        "catalog_sync.last_error": sync_error,
        "hardcover.api_key": hardcover_key,
    }
    db_connection.executemany(
        "INSERT INTO settings (key, value) VALUES (?, ?)", [(k, v) for k, v in values.items() if v is not None]
    )
    for table in ("grimmory_admin_settings", "library_settings", "library_sync_state", "search_settings"):
        db_connection.execute(f"DROP TABLE {table}")



def _m004_one_reading_sessions_table(db_connection: sqlite3.Connection) -> None:
    # Ebook, audiobook and physical sessions in one table, told apart by `source`. Grimmory rows
    # keep grimmory_session_id; physical rows keep their own ids, which the session log exposes.
    db_connection.execute(
        """
        CREATE TABLE reading_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id INTEGER NOT NULL REFERENCES tbr_entries(id) ON DELETE CASCADE,
            source TEXT NOT NULL CHECK (source IN ('ebook', 'audiobook', 'physical')),
            grimmory_session_id INTEGER,  -- Grimmory's own id; NULL for physical
            start_time TEXT NOT NULL,
            end_time TEXT,
            duration_seconds INTEGER,
            end_progress REAL,            -- Grimmory only, 0-100
            progress_delta REAL,          -- Grimmory only, percentage points
            start_page INTEGER,           -- physical only
            end_page INTEGER,             -- physical only
            deleted_at TEXT,              -- hidden by the user; kept so a resync never re-adds it
            UNIQUE (entry_id, source, grimmory_session_id)
        )
        """
    )
    db_connection.execute(
        """
        INSERT INTO reading_sessions (id, entry_id, source, start_time, end_time, start_page, end_page)
        SELECT id, entry_id, 'physical', start_time, end_time, start_page, end_page
        FROM physical_reading_sessions
        """
    )
    db_connection.execute(
        """
        INSERT INTO reading_sessions
            (entry_id, source, grimmory_session_id, start_time, end_time, duration_seconds,
             end_progress, progress_delta, deleted_at)
        SELECT entry_id, lower(book_type), grimmory_session_id, start_time, end_time,
               duration_seconds, end_progress, progress_delta, deleted_at
        FROM cached_reading_sessions
        ORDER BY id
        """
    )
    db_connection.execute("CREATE INDEX reading_sessions_by_entry ON reading_sessions (entry_id, source)")
    db_connection.execute("DROP TABLE physical_reading_sessions")
    db_connection.execute("DROP TABLE cached_reading_sessions")


def _m005_editions(db_connection: sqlite3.Connection) -> None:
    # A book's Grimmory copies become `editions` rows (one per Grimmory book id, ever), replacing
    # books.grimmory_book_id/manual_match_grimmory_id/format, linked_editions and audiobook_pairings.
    q = db_connection.execute

    # 1. Local books sharing a Grimmory id are duplicates (issue #22): merge each group into one.
    groups = q(
        "SELECT grimmory_book_id FROM books WHERE grimmory_book_id IS NOT NULL"
        " GROUP BY grimmory_book_id HAVING COUNT(*) > 1"
    ).fetchall()
    for (grimmory_id,) in groups:
        rows = q(
            """
            SELECT b.*, (SELECT COUNT(*) FROM tbr_entries e WHERE e.book_id = b.id) AS entry_count
            FROM books b WHERE grimmory_book_id = ?
            ORDER BY entry_count > 0 DESC, isbn IS NOT NULL DESC, id
            """,
            (grimmory_id,),
        ).fetchall()
        keep, others = rows[0], rows[1:]
        for other in others:
            for entry_id, user_id in q("SELECT id, user_id FROM tbr_entries WHERE book_id = ?", (other["id"],)).fetchall():
                existing = q(
                    "SELECT id FROM tbr_entries WHERE book_id = ? AND user_id = ?", (keep["id"], user_id)
                ).fetchone()
                if existing is None:
                    q("UPDATE tbr_entries SET book_id = ? WHERE id = ?", (keep["id"], entry_id))
                else:  # same reader on both copies: keep one entry, move its sessions over
                    q("UPDATE OR IGNORE reading_sessions SET entry_id = ? WHERE entry_id = ?", (existing[0], entry_id))
                    q("DELETE FROM tbr_entries WHERE id = ?", (entry_id,))
            q("DELETE FROM books WHERE id = ?", (other["id"],))
            for column in ("author", "cover_url", "published_date", "page_count", "cover_color", "isbn",
                           "manual_match_grimmory_id"):
                q(f"UPDATE books SET {column} = ? WHERE id = ? AND {column} IS NULL", (other[column], keep["id"]))

    # 2. Paired ebooks nobody has on a shelf yet still need a book to hang the pair on.
    q(
        """
        INSERT INTO books (title, author, isbn, published_date, grimmory_book_id, format)
        SELECT c.title, (SELECT group_concat(value, ', ') FROM json_each(COALESCE(c.authors, '[]'))),
               CASE WHEN EXISTS (SELECT 1 FROM books x WHERE x.isbn = COALESCE(c.isbn13, c.isbn10))
                    THEN NULL ELSE COALESCE(c.isbn13, c.isbn10) END,
               c.published_date, c.grimmory_id, c.format
        FROM (SELECT DISTINCT ebook_grimmory_id FROM linked_editions) l
        JOIN library_catalog c ON c.grimmory_id = l.ebook_grimmory_id
        WHERE NOT EXISTS (SELECT 1 FROM books b WHERE b.grimmory_book_id = l.ebook_grimmory_id)
        GROUP BY c.grimmory_id
        """
    )

    q(
        """
        CREATE TABLE editions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK (kind IN ('ebook', 'audiobook')),
            source TEXT NOT NULL DEFAULT 'grimmory',
            source_id INTEGER NOT NULL,     -- the book's id on that source (Grimmory book id)
            format TEXT,                    -- file type from the source: EPUB, AZW3, AUDIOBOOK...
            manual INTEGER NOT NULL DEFAULT 0,  -- set by an admin (match or pairing), not the matcher
            UNIQUE (source, source_id),
            UNIQUE (book_id, kind)
        )
        """
    )
    q(
        """
        INSERT INTO editions (book_id, kind, source_id, format, manual)
        SELECT id, CASE WHEN format = 'AUDIOBOOK' THEN 'audiobook' ELSE 'ebook' END,
               grimmory_book_id, format, manual_match_grimmory_id IS NOT NULL
        FROM books WHERE grimmory_book_id IS NOT NULL
        """
    )
    q(
        """
        INSERT OR IGNORE INTO editions (book_id, kind, source_id, format, manual)
        SELECT e.book_id, 'audiobook', l.edition_grimmory_id, l.format, 1
        FROM linked_editions l JOIN editions e ON e.source_id = l.ebook_grimmory_id AND e.kind = 'ebook'
        """
    )
    for column in ("grimmory_book_id", "manual_match_grimmory_id", "format"):
        q(f"ALTER TABLE books DROP COLUMN {column}")
    q("DROP TABLE linked_editions")
    q("DROP TABLE audiobook_pairings")

def _m006_reading_ledger(db_connection: sqlite3.Connection) -> None:
    db_connection.executescript(
        """
        -- Page-equivalents and time read per entry per local day (app/domain/ledger.py). Derived:
        -- rebuilt from reading_sessions by library_check.recompute_entry, never edited by hand.
        CREATE TABLE daily_reading (
            entry_id INTEGER NOT NULL REFERENCES tbr_entries(id) ON DELETE CASCADE,
            day TEXT NOT NULL,
            pages REAL NOT NULL,
            seconds INTEGER NOT NULL,
            estimated INTEGER NOT NULL DEFAULT 0,  -- spread over the span: no usable sessions
            PRIMARY KEY (entry_id, day)
        );
        -- Each change sync sees in an audiobook's overall % (Grimmory's sessions carry no
        -- position); the ledger spreads each change over the listening in between.
        CREATE TABLE audiobook_progress_snapshots (
            entry_id INTEGER NOT NULL REFERENCES tbr_entries(id) ON DELETE CASCADE,
            seen_at TEXT NOT NULL,
            percent REAL NOT NULL
        );
        CREATE INDEX audiobook_progress_snapshots_by_entry ON audiobook_progress_snapshots(entry_id);
        -- What sync already knew becomes the first snapshot.
        INSERT INTO audiobook_progress_snapshots (entry_id, seen_at, percent)
        SELECT id, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), audiobook_progress_percent
        FROM tbr_entries WHERE audiobook_progress_percent IS NOT NULL;
        """
    )

def _m007_pace_window(db_connection: sqlite3.Connection) -> None:
    # app/domain/pace.py WINDOWS: last_30 | last_90 | year_average | last_year
    db_connection.execute("ALTER TABLE users ADD COLUMN pace_window TEXT NOT NULL DEFAULT 'last_90'")

def _m008_drop_audiobook_snapshots(db_connection: sqlite3.Connection) -> None:
    # Listening now shares the ground between known positions by minutes (app/domain/ledger.py);
    # the snapshots credited BooKnook's own 100% write-backs to listening.
    db_connection.execute("DROP TABLE audiobook_progress_snapshots")


def _m009_daily_reading_by_edition(db_connection: sqlite3.Connection) -> None:
    # The ledger's pages and seconds split by edition, for the Stats format mix.
    for source in ("ebook", "audiobook", "physical"):
        db_connection.execute(f"ALTER TABLE daily_reading ADD COLUMN {source}_pages REAL NOT NULL DEFAULT 0")
        db_connection.execute(f"ALTER TABLE daily_reading ADD COLUMN {source}_seconds INTEGER NOT NULL DEFAULT 0")


def _m010_cover_versions(db_connection: sqlite3.Connection) -> None:
    # Grimmory's coverUpdatedOn, on the catalog and on the book whose cover file it produced; a
    # difference re-downloads the cover. NULL on every book refreshes all covers once.
    db_connection.execute("ALTER TABLE library_catalog ADD COLUMN cover_updated_on TEXT")
    db_connection.execute("ALTER TABLE books ADD COLUMN cover_updated_on TEXT")


# Append-only: MIGRATIONS[n - 1] upgrades a database from version n - 1 to n.
MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [
    _m001_baseline,
    _m002_goals_per_year,
    _m003_settings_and_one_service_account,
    _m004_one_reading_sessions_table,
    _m005_editions,
    _m006_reading_ledger,
    _m007_pace_window,
    _m008_drop_audiobook_snapshots,
    _m009_daily_reading_by_edition,
    _m010_cover_versions,
]
LATEST_VERSION = len(MIGRATIONS)


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _database_file(conn: sqlite3.Connection) -> Optional[str]:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return row[2] or None  # empty for :memory:
    return None


def _has_tables(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1").fetchone() is not None


# Function Name: backup_database
# Description: Copies the live database with SQLite's online backup API (safe while in use).
# Parameters:
# - conn (sqlite3.Connection): connection to the database to copy.
# - label (str): "auto" (pruned to AUTO_BACKUPS_KEPT) or "manual" (never pruned).
# - backup_dir (Optional[str]): destination folder; defaults to backups/ beside the database.
# Returns: Path of the backup file, or None for an in-memory database.
def backup_database(
    conn: sqlite3.Connection, label: str = "manual", backup_dir: Optional[str] = None
) -> Optional[str]:
    db_file = _database_file(conn)
    if db_file is None:
        return None
    backup_dir = backup_dir or os.path.join(os.path.dirname(db_file), "backups")
    os.makedirs(backup_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(db_file))[0]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    dest = os.path.join(backup_dir, f"{stem}-{stamp}-v{schema_version(conn)}-{label}.db")
    target = sqlite3.connect(dest)
    try:
        conn.backup(target)
    finally:
        target.close()
    if label == "auto":
        old = sorted(glob.glob(os.path.join(backup_dir, f"{stem}-*-auto.db")))[:-AUTO_BACKUPS_KEPT]
        for path in old:
            os.remove(path)
    return dest


# Function Name: migrate
# Description: Runs every pending migration in order, backing up an existing database first.
# Parameters:
# - conn (sqlite3.Connection): connection to the database to upgrade.
# Returns: None. Raises RuntimeError if the database is newer than this code.
def migrate(conn: sqlite3.Connection) -> None:
    current = schema_version(conn)
    if current > LATEST_VERSION:
        raise RuntimeError(
            f"Database is at schema v{current} but this build only knows v{LATEST_VERSION}; "
            "deploy a newer build or restore a backup."
        )
    if current == LATEST_VERSION:
        return
    if _has_tables(conn):
        backup = backup_database(conn, label="auto")
        if backup:
            logger.info("Backed up database to %s before migrating", backup)
    for version in range(current + 1, LATEST_VERSION + 1):
        MIGRATIONS[version - 1](conn)
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
        logger.info("Database migrated to schema v%d", version)


if __name__ == "__main__":
    # python -m app.migrations backup  -> manual backup; with no argument, migrate.
    from app.models import get_connection

    _conn = get_connection()
    try:
        if sys.argv[1:] == ["backup"]:
            print(backup_database(_conn, label="manual"))
        else:
            migrate(_conn)
            print(f"Database at schema v{schema_version(_conn)}")
    finally:
        _conn.close()
