"""SQLite CRUD layer; the schema lives in app/migrations.py."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)
DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tbr.db")


def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    if db_path is None:
        db_path = os.environ.get("TBR_DB_PATH", DEFAULT_DB_PATH)
    # check_same_thread=False: FastAPI's generator dependencies (see get_db below) can run their
    # setup and teardown on different threadpool worker threads for the same request.
    db_connection = sqlite3.connect(db_path, check_same_thread=False)
    db_connection.row_factory = sqlite3.Row
    db_connection.execute("PRAGMA foreign_keys = ON")
    return db_connection


@dataclass
class User:
    id: int
    name: str
    view_preference: str = "spine"
    onboarded: bool = False
    grimmory_refresh_token: Optional[str] = None
    spice_level: int = 0
    calendar_view_preference: str = "grid"
    want_to_read_shelf_id: Optional[int] = None
    sync_to_device_enabled: bool = False
    sync_to_device_shelf_id: Optional[int] = None
    pace_window: str = "last_90"


@dataclass
class Book:
    id: int
    title: str
    author: Optional[str]
    isbn: Optional[str]
    cover_url: Optional[str]
    published_date: Optional[str] = None
    page_count: Optional[int] = None
    grimmory_book_id: Optional[int] = None
    cover_color: Optional[str] = None
    manual_match_grimmory_id: Optional[int] = None
    format: Optional[str] = None


@dataclass
class TBREntry:
    id: int
    user_id: int
    book_id: int
    status: str
    added_at: str
    finished_at: Optional[str] = None
    started_at: Optional[str] = None
    started_at_manual: bool = False
    rating: Optional[int] = None
    sort_order: Optional[int] = None
    audiobook_progress_percent: Optional[float] = None
    owns_physical: bool = False
    physical_page_count: Optional[int] = None
    reading_progress_percent: Optional[float] = None


@dataclass
class TBREntryDetail:
    id: int
    status: str
    added_at: str
    book: Book
    owned: Optional[bool] = None
    # Drives the "Audiobook available" badge (a paired audiobook edition). None when `owned`
    # is also None (library-check unconfigured).
    has_paired_audiobook: Optional[bool] = None
    finished_at: Optional[str] = None
    started_at: Optional[str] = None
    started_at_manual: bool = False
    rating: Optional[int] = None
    sort_order: Optional[int] = None
    audiobook_progress_percent: Optional[float] = None
    owns_physical: bool = False
    physical_page_count: Optional[int] = None
    reading_progress_percent: Optional[float] = None


@dataclass
class PhysicalReadingSession:
    id: int
    entry_id: int
    start_time: str
    end_time: str
    start_page: int
    end_page: int


@dataclass
class AggregateTBREntry:
    book: Book
    wanted_by: list[str]
    owned: Optional[bool] = None


@dataclass
class LibraryCatalogEntry:
    title: str
    isbn13: Optional[str]
    isbn10: Optional[str]
    authors: list[str] = field(default_factory=list)
    published_date: Optional[str] = None
    grimmory_id: Optional[int] = None
    format: Optional[str] = None
    cover_updated_on: Optional[str] = None


@dataclass
class LinkedEdition:
    edition_grimmory_id: int
    ebook_grimmory_id: int
    format: str


@dataclass
class LibrarySyncState:
    last_synced_at: Optional[str]
    last_error: Optional[str]


@dataclass
class ServiceAccount:
    """The one Grimmory account BooKnook signs in with on its own (catalog, covers, spice scale)."""

    username: Optional[str]
    password: Optional[str]

    @property
    def is_complete(self) -> bool:
        return bool(self.username and self.password)


@dataclass
class Goal:
    id: int
    user_id: int
    year: int
    target_count: int
    created_at: str


def _row_to_user(row: sqlite3.Row) -> User:
    return User(
        id=row["id"],
        name=row["name"],
        view_preference=row["view_preference"],
        onboarded=bool(row["onboarded"]),
        grimmory_refresh_token=row["grimmory_refresh_token"],
        spice_level=row["spice_level"],
        calendar_view_preference=row["calendar_view_preference"],
        want_to_read_shelf_id=row["want_to_read_shelf_id"],
        sync_to_device_enabled=bool(row["sync_to_device_enabled"]),
        sync_to_device_shelf_id=row["sync_to_device_shelf_id"],
        pace_window=row["pace_window"],
    )


def _row_to_book(row: sqlite3.Row, id_column: str = "id") -> Book:
    # id_column supports a joined query that had to alias books.id, e.g. "AS book_id".
    return Book(
        id=row[id_column],
        title=row["title"],
        author=row["author"],
        isbn=row["isbn"],
        cover_url=row["cover_url"],
        published_date=row["published_date"],
        page_count=row["page_count"],
        grimmory_book_id=row["grimmory_book_id"],
        cover_color=row["cover_color"],
        manual_match_grimmory_id=row["manual_match_grimmory_id"],
        format=row["format"],
    )


def _row_to_tbr_entry(row: sqlite3.Row) -> TBREntry:
    return TBREntry(
        id=row["id"],
        user_id=row["user_id"],
        book_id=row["book_id"],
        status=row["status"],
        added_at=row["added_at"],
        finished_at=row["finished_at"],
        started_at=row["started_at"],
        started_at_manual=bool(row["started_at_manual"]),
        rating=row["rating"],
        sort_order=row["sort_order"],
        audiobook_progress_percent=row["audiobook_progress_percent"],
        owns_physical=bool(row["owns_physical"]),
        physical_page_count=row["physical_page_count"],
        reading_progress_percent=row["reading_progress_percent"],
    )


# --- users ---

def list_users(db_connection: sqlite3.Connection) -> list[User]:
    rows = db_connection.execute("SELECT * FROM users ORDER BY id").fetchall()
    return [_row_to_user(r) for r in rows]


def get_user(db_connection: sqlite3.Connection, user_id: int) -> Optional[User]:
    row = db_connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _row_to_user(row) if row else None


def get_user_by_name(db_connection: sqlite3.Connection, name: str) -> Optional[User]:
    row = db_connection.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
    return _row_to_user(row) if row else None


def create_user(db_connection: sqlite3.Connection, name: str) -> User:
    cur = db_connection.execute("INSERT INTO users (name) VALUES (?)", (name,))
    db_connection.commit()
    return get_user(db_connection, cur.lastrowid)


def get_or_create_user(db_connection: sqlite3.Connection, name: str) -> User:
    """Looks up a user by their Grimmory username, creating a local record on first login."""
    existing = get_user_by_name(db_connection, name)
    if existing:
        return existing
    return create_user(db_connection, name)


def set_view_preference(db_connection: sqlite3.Connection, user_id: int, view: str) -> None:
    db_connection.execute("UPDATE users SET view_preference = ? WHERE id = ?", (view, user_id))
    db_connection.commit()


def set_calendar_view_preference(db_connection: sqlite3.Connection, user_id: int, view: str) -> None:
    db_connection.execute(
        "UPDATE users SET calendar_view_preference = ? WHERE id = ?", (view, user_id)
    )
    db_connection.commit()


def set_pace_window(db_connection: sqlite3.Connection, user_id: int, window: str) -> None:
    db_connection.execute("UPDATE users SET pace_window = ? WHERE id = ?", (window, user_id))
    db_connection.commit()


def set_onboarded(db_connection: sqlite3.Connection, user_id: int) -> None:
    db_connection.execute("UPDATE users SET onboarded = 1 WHERE id = ?", (user_id,))
    db_connection.commit()


def set_grimmory_refresh_token(
    db_connection: sqlite3.Connection, user_id: int, refresh_token: Optional[str]
) -> None:
    """Set to a new value on every successful login/refresh (Grimmory rotates refresh tokens on
    each use — see app/sources/grimmory/auth.py), or cleared to None once a refresh attempt is rejected,
    so its presence means "believed valid," not "guaranteed valid until proven otherwise"."""
    db_connection.execute(
        "UPDATE users SET grimmory_refresh_token = ? WHERE id = ?", (refresh_token, user_id)
    )
    db_connection.commit()


def set_spice_level(db_connection: sqlite3.Connection, user_id: int, spice_level: int) -> None:
    db_connection.execute("UPDATE users SET spice_level = ? WHERE id = ?", (spice_level, user_id))
    db_connection.commit()


def set_want_to_read_shelf_id(
    db_connection: sqlite3.Connection, user_id: int, shelf_id: Optional[int]
) -> None:
    db_connection.execute(
        "UPDATE users SET want_to_read_shelf_id = ? WHERE id = ?", (shelf_id, user_id)
    )
    db_connection.commit()


def set_sync_to_device_enabled(db_connection: sqlite3.Connection, user_id: int, enabled: bool) -> None:
    db_connection.execute(
        "UPDATE users SET sync_to_device_enabled = ? WHERE id = ?", (int(enabled), user_id)
    )
    db_connection.commit()


def set_sync_to_device_shelf_id(
    db_connection: sqlite3.Connection, user_id: int, shelf_id: Optional[int]
) -> None:
    db_connection.execute(
        "UPDATE users SET sync_to_device_shelf_id = ? WHERE id = ?", (shelf_id, user_id)
    )
    db_connection.commit()


# --- books ---
# A book's Grimmory id, manual-match flag and file format live on its main edition: the ebook,
# else whichever edition it has. Book keeps them as plain fields so callers needn't join.
_BOOK_COLUMNS = """
    books.id AS book_id, books.title, books.author, books.isbn, books.cover_url,
    books.published_date, books.page_count, books.cover_color,
    main.source_id AS grimmory_book_id,
    CASE WHEN main.manual THEN main.source_id END AS manual_match_grimmory_id,
    main.format AS format"""
_MAIN_EDITION_JOIN = """
    LEFT JOIN editions main ON main.id = (
        SELECT id FROM editions WHERE book_id = books.id ORDER BY kind != 'ebook', id LIMIT 1
    )"""

def get_book(db_connection: sqlite3.Connection, book_id: int) -> Optional[Book]:
    row = db_connection.execute(
        f"SELECT {_BOOK_COLUMNS} FROM books {_MAIN_EDITION_JOIN} WHERE books.id = ?", (book_id,)
    ).fetchone()
    return _row_to_book(row, id_column="book_id") if row else None


def get_book_by_isbn(db_connection: sqlite3.Connection, isbn: str) -> Optional[Book]:
    row = db_connection.execute(
        f"SELECT {_BOOK_COLUMNS} FROM books {_MAIN_EDITION_JOIN} WHERE books.isbn = ?", (isbn,)
    ).fetchone()
    return _row_to_book(row, id_column="book_id") if row else None


def list_books(db_connection: sqlite3.Connection) -> list[Book]:
    rows = db_connection.execute(
        f"SELECT {_BOOK_COLUMNS} FROM books {_MAIN_EDITION_JOIN} ORDER BY books.id"
    ).fetchall()
    return [_row_to_book(r, id_column="book_id") for r in rows]


def find_book_id_claiming_grimmory_id(
    db_connection: sqlite3.Connection, grimmory_id: int, exclude_book_id: Optional[int] = None
) -> Optional[int]:
    row = db_connection.execute(
        """
        SELECT book_id FROM editions
        WHERE source = 'grimmory' AND source_id = ? AND kind = 'ebook' AND (? IS NULL OR book_id != ?)
        """,
        (grimmory_id, exclude_book_id, exclude_book_id),
    ).fetchone()
    return row["book_id"] if row else None


def find_book_id_for_grimmory_id(db_connection: sqlite3.Connection, grimmory_id: int) -> Optional[int]:
    """The local book holding this Grimmory book as any edition."""
    row = db_connection.execute(
        "SELECT book_id FROM editions WHERE source = 'grimmory' AND source_id = ?", (grimmory_id,)
    ).fetchone()
    return row["book_id"] if row else None


def create_book(
    db_connection: sqlite3.Connection,
    title: str,
    author: Optional[str] = None,
    isbn: Optional[str] = None,
    cover_url: Optional[str] = None,
    published_date: Optional[str] = None,
) -> Book:
    """Creates a book, or returns the existing one if the ISBN already exists."""
    if isbn:
        existing = get_book_by_isbn(db_connection, isbn)
        if existing:
            return existing
    cur = db_connection.execute(
        "INSERT INTO books (title, author, isbn, cover_url, published_date) VALUES (?, ?, ?, ?, ?)",
        (title, author, isbn, cover_url, published_date),
    )
    db_connection.commit()
    return get_book(db_connection, cur.lastrowid)


# --- tbr_entries ---

def get_tbr_entry(db_connection: sqlite3.Connection, entry_id: int) -> Optional[TBREntry]:
    row = db_connection.execute("SELECT * FROM tbr_entries WHERE id = ?", (entry_id,)).fetchone()
    return _row_to_tbr_entry(row) if row else None


def list_tbr_entries_for_user(db_connection: sqlite3.Connection, user_id: int) -> list[TBREntry]:
    rows = db_connection.execute(
        "SELECT * FROM tbr_entries WHERE user_id = ? ORDER BY added_at DESC", (user_id,)
    ).fetchall()
    return [_row_to_tbr_entry(r) for r in rows]


def list_all_tbr_entries(db_connection: sqlite3.Connection) -> list[TBREntry]:
    rows = db_connection.execute("SELECT * FROM tbr_entries ORDER BY added_at DESC").fetchall()
    return [_row_to_tbr_entry(r) for r in rows]


def list_tbr_entries_with_books(db_connection: sqlite3.Connection, user_id: int) -> list[TBREntryDetail]:
    rows = db_connection.execute(
        f"""
        SELECT tbr_entries.id AS entry_id, tbr_entries.status, tbr_entries.added_at,
               tbr_entries.finished_at, tbr_entries.started_at, tbr_entries.started_at_manual,
               tbr_entries.rating, tbr_entries.sort_order, tbr_entries.audiobook_progress_percent,
               tbr_entries.owns_physical, tbr_entries.physical_page_count,
               tbr_entries.reading_progress_percent,
               {_BOOK_COLUMNS}
        FROM tbr_entries
        JOIN books ON books.id = tbr_entries.book_id {_MAIN_EDITION_JOIN}
        WHERE tbr_entries.user_id = ?
        ORDER BY tbr_entries.added_at DESC
        """,
        (user_id,),
    ).fetchall()
    return [
        TBREntryDetail(
            id=row["entry_id"],
            status=row["status"],
            added_at=row["added_at"],
            finished_at=row["finished_at"],
            started_at=row["started_at"],
            started_at_manual=bool(row["started_at_manual"]),
            rating=row["rating"],
            sort_order=row["sort_order"],
            audiobook_progress_percent=row["audiobook_progress_percent"],
            owns_physical=bool(row["owns_physical"]),
            physical_page_count=row["physical_page_count"],
            reading_progress_percent=row["reading_progress_percent"],
            book=_row_to_book(row, id_column="book_id"),
        )
        for row in rows
    ]


def list_aggregate_tbr(db_connection: sqlite3.Connection) -> list[AggregateTBREntry]:
    """All TBR entries across every user, deduplicated by book, with who wants each."""
    rows = db_connection.execute(
        f"""
        SELECT {_BOOK_COLUMNS}, users.name AS user_name
        FROM tbr_entries
        JOIN books ON books.id = tbr_entries.book_id {_MAIN_EDITION_JOIN}
        JOIN users ON users.id = tbr_entries.user_id
        ORDER BY books.title COLLATE NOCASE, users.name COLLATE NOCASE
        """
    ).fetchall()

    entries: dict[int, AggregateTBREntry] = {}
    for row in rows:
        book_id = row["book_id"]
        if book_id not in entries:
            entries[book_id] = AggregateTBREntry(book=_row_to_book(row, id_column="book_id"), wanted_by=[])
        entries[book_id].wanted_by.append(row["user_name"])
    return list(entries.values())


def add_tbr_entry(db_connection: sqlite3.Connection, user_id: int, book_id: int, status: str = "wanted") -> TBREntry:
    # New wanted entries go to the bottom of the manually-ordered shelf (highest sort_order last).
    sort_order = None
    if status == "wanted":
        row = db_connection.execute(
            "SELECT MAX(sort_order) AS max_order FROM tbr_entries WHERE user_id = ? AND status = 'wanted'",
            (user_id,),
        ).fetchone()
        sort_order = (row["max_order"] + 1) if row["max_order"] is not None else 0

    cur = db_connection.execute(
        "INSERT OR IGNORE INTO tbr_entries (user_id, book_id, status, sort_order) VALUES (?, ?, ?, ?)",
        (user_id, book_id, status, sort_order),
    )
    db_connection.commit()
    if cur.lastrowid and cur.rowcount:
        return get_tbr_entry(db_connection, cur.lastrowid)
    row = db_connection.execute(
        "SELECT * FROM tbr_entries WHERE user_id = ? AND book_id = ?", (user_id, book_id)
    ).fetchone()
    return _row_to_tbr_entry(row)


def remove_tbr_entry(db_connection: sqlite3.Connection, entry_id: int) -> None:
    db_connection.execute("DELETE FROM tbr_entries WHERE id = ?", (entry_id,))
    db_connection.commit()


def set_tbr_entry_status(
    db_connection: sqlite3.Connection, entry_id: int, status: str, finished_at: Optional[str] = None
) -> None:
    db_connection.execute(
        "UPDATE tbr_entries SET status = ?, finished_at = ? WHERE id = ?",
        (status, finished_at, entry_id),
    )
    db_connection.commit()


def set_tbr_entry_started_at(
    db_connection: sqlite3.Connection, entry_id: int, started_at: Optional[str], manual: bool = False
) -> None:
    db_connection.execute(
        "UPDATE tbr_entries SET started_at = ?, started_at_manual = ? WHERE id = ?",
        (started_at, int(manual), entry_id),
    )
    db_connection.commit()


def set_tbr_entry_finished_at(
    db_connection: sqlite3.Connection, entry_id: int, finished_at: Optional[str]
) -> None:
    db_connection.execute(
        "UPDATE tbr_entries SET finished_at = ? WHERE id = ?", (finished_at, entry_id)
    )
    db_connection.commit()


def set_wanted_order(db_connection: sqlite3.Connection, user_id: int, entry_ids: list[int]) -> None:
    """Sets sort_order for each id in entry_ids to its index in that list (0 = first). Scoped to
    `WHERE user_id = ? AND status = 'wanted'` so a request can't reorder another user's entries or
    silently repurpose this to reorder a reading/finished entry, which ignores sort_order entirely
    (see the column's comment in migrations.BASELINE_SCHEMA_SQL)."""
    db_connection.executemany(
        "UPDATE tbr_entries SET sort_order = ? WHERE id = ? AND user_id = ? AND status = 'wanted'",
        [(index, entry_id, user_id) for index, entry_id in enumerate(entry_ids)],
    )
    db_connection.commit()


def set_book_cover_url(
    db_connection: sqlite3.Connection, book_id: int, cover_url: str, cover_updated_on: Optional[str] = None
) -> None:
    # A new cover file needs its color sampled again.
    db_connection.execute(
        "UPDATE books SET cover_url = ?, cover_updated_on = ?, cover_color = NULL WHERE id = ?",
        (cover_url, cover_updated_on, book_id),
    )
    db_connection.commit()


def cover_versions(db_connection: sqlite3.Connection) -> dict[int, Optional[str]]:
    """Book id -> the Grimmory coverUpdatedOn its stored cover file came from."""
    return {r[0]: r[1] for r in db_connection.execute("SELECT id, cover_updated_on FROM books")}


def set_book_cover_color(db_connection: sqlite3.Connection, book_id: int, cover_color: str) -> None:
    db_connection.execute("UPDATE books SET cover_color = ? WHERE id = ?", (cover_color, book_id))
    db_connection.commit()


def covers_dir() -> str:
    db_path = os.environ.get("TBR_DB_PATH", DEFAULT_DB_PATH)
    path = os.path.join(os.path.dirname(db_path), "covers")
    os.makedirs(path, exist_ok=True)
    return path


def set_book_page_count(db_connection: sqlite3.Connection, book_id: int, page_count: Optional[int]) -> None:
    db_connection.execute("UPDATE books SET page_count = ? WHERE id = ?", (page_count, book_id))
    db_connection.commit()


def _main_edition_id(db_connection: sqlite3.Connection, book_id: int) -> Optional[int]:
    row = db_connection.execute(
        "SELECT id FROM editions WHERE book_id = ? ORDER BY kind != 'ebook', id LIMIT 1", (book_id,)
    ).fetchone()
    return row["id"] if row else None


def set_book_format(db_connection: sqlite3.Connection, book_id: int, book_format: Optional[str]) -> None:
    edition_id = _main_edition_id(db_connection, book_id)
    if edition_id is not None:
        db_connection.execute("UPDATE editions SET format = ? WHERE id = ?", (book_format, edition_id))
        db_connection.commit()


# Function Name: set_book_grimmory_id
# Description: Points a book's main edition at a Grimmory book, or removes it (None). Skipped when
#   another local book already holds that Grimmory id, so one Grimmory book never has two copies.
# Parameters:
# - db_connection: Database connection.
# - book_id (int): Local book id.
# - grimmory_book_id (Optional[int]): Grimmory book id, or None to clear it.
# - manual (Optional[bool]): Set or clear the admin-match flag; None keeps it as is.
# Returns: Whether the book now holds that id (bool)
def set_book_grimmory_id(
    db_connection: sqlite3.Connection,
    book_id: int,
    grimmory_book_id: Optional[int],
    manual: Optional[bool] = None,
) -> bool:
    edition_id = _main_edition_id(db_connection, book_id)
    if grimmory_book_id is None:
        if edition_id is not None:
            db_connection.execute("DELETE FROM editions WHERE id = ?", (edition_id,))
            db_connection.commit()
        return True
    holder = find_book_id_for_grimmory_id(db_connection, grimmory_book_id)
    if holder is not None and holder != book_id:
        logger.warning("Grimmory book %s already belongs to book %s; not giving it to book %s",
                       grimmory_book_id, holder, book_id)
        return False
    if edition_id is None:
        db_connection.execute(
            "INSERT INTO editions (book_id, kind, source_id, manual) VALUES (?, 'ebook', ?, ?)",
            (book_id, grimmory_book_id, bool(manual)),
        )
    else:
        db_connection.execute(
            "UPDATE editions SET source_id = ?, manual = COALESCE(?, manual) WHERE id = ?",
            (grimmory_book_id, manual, edition_id),
        )
    db_connection.commit()
    return True


def set_tbr_entry_rating(db_connection: sqlite3.Connection, entry_id: int, rating: Optional[int]) -> None:
    db_connection.execute("UPDATE tbr_entries SET rating = ? WHERE id = ?", (rating, entry_id))
    db_connection.commit()


def set_tbr_entry_audiobook_progress_percent(
    db_connection: sqlite3.Connection, entry_id: int, percent: Optional[float]
) -> None:
    db_connection.execute(
        "UPDATE tbr_entries SET audiobook_progress_percent = ? WHERE id = ?", (percent, entry_id)
    )
    db_connection.commit()


def replace_daily_reading(db_connection: sqlite3.Connection, entry_id: int, days) -> None:
    db_connection.execute("DELETE FROM daily_reading WHERE entry_id = ?", (entry_id,))
    db_connection.executemany(
        """
        INSERT INTO daily_reading (entry_id, day, pages, seconds, estimated,
            ebook_pages, ebook_seconds, audiobook_pages, audiobook_seconds, physical_pages, physical_seconds)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (entry_id, d.day.isoformat(), d.pages, d.seconds, int(d.estimated),
             *(value for source in ("ebook", "audiobook", "physical") for value in d.by_source.get(source, (0.0, 0))))
            for d in days
        ],
    )
    db_connection.commit()


def list_daily_reading(db_connection: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    return db_connection.execute(
        """
        SELECT d.*
        FROM daily_reading d JOIN tbr_entries e ON e.id = d.entry_id
        WHERE e.user_id = ? ORDER BY d.day, d.entry_id
        """,
        (user_id,),
    ).fetchall()


def set_tbr_entry_reading_progress_percent(
    db_connection: sqlite3.Connection, entry_id: int, percent: Optional[float]
) -> None:
    db_connection.execute(
        "UPDATE tbr_entries SET reading_progress_percent = ? WHERE id = ?", (percent, entry_id)
    )
    db_connection.commit()


def set_tbr_entry_owns_physical(db_connection: sqlite3.Connection, entry_id: int, owns_physical: bool) -> None:
    db_connection.execute(
        "UPDATE tbr_entries SET owns_physical = ? WHERE id = ?", (int(owns_physical), entry_id)
    )
    db_connection.commit()


def set_tbr_entry_physical_page_count(
    db_connection: sqlite3.Connection, entry_id: int, physical_page_count: Optional[int]
) -> None:
    db_connection.execute(
        "UPDATE tbr_entries SET physical_page_count = ? WHERE id = ?", (physical_page_count, entry_id)
    )
    db_connection.commit()


# --- reading_sessions ---
# One table for ebook, audiobook and physical sessions (`source`). Callers still use book_type
# "EBOOK"/"AUDIOBOOK" for Grimmory rows; it maps to source "ebook"/"audiobook".


def _row_to_physical_reading_session(row: sqlite3.Row) -> PhysicalReadingSession:
    return PhysicalReadingSession(
        id=row["id"],
        entry_id=row["entry_id"],
        start_time=row["start_time"],
        end_time=row["end_time"],
        start_page=row["start_page"],
        end_page=row["end_page"],
    )


def add_physical_reading_session(
    db_connection: sqlite3.Connection,
    entry_id: int,
    start_time: str,
    end_time: str,
    start_page: int,
    end_page: int,
) -> PhysicalReadingSession:
    cur = db_connection.execute(
        """
        INSERT INTO reading_sessions (entry_id, source, start_time, end_time, start_page, end_page)
        VALUES (?, 'physical', ?, ?, ?, ?)
        """,
        (entry_id, start_time, end_time, start_page, end_page),
    )
    db_connection.commit()
    return get_physical_reading_session(db_connection, cur.lastrowid)


def get_physical_reading_session(
    db_connection: sqlite3.Connection, session_id: int
) -> Optional[PhysicalReadingSession]:
    row = db_connection.execute(
        "SELECT * FROM reading_sessions WHERE id = ? AND source = 'physical'", (session_id,)
    ).fetchone()
    return _row_to_physical_reading_session(row) if row else None


def list_physical_reading_sessions(
    db_connection: sqlite3.Connection, entry_id: int
) -> list[PhysicalReadingSession]:
    rows = db_connection.execute(
        "SELECT * FROM reading_sessions WHERE entry_id = ? AND source = 'physical' ORDER BY start_time, id",
        (entry_id,),
    ).fetchall()
    return [_row_to_physical_reading_session(r) for r in rows]


def update_physical_reading_session(
    db_connection: sqlite3.Connection,
    session_id: int,
    start_time: str,
    end_time: str,
    start_page: int,
    end_page: int,
) -> None:
    db_connection.execute(
        """
        UPDATE reading_sessions
        SET start_time = ?, end_time = ?, start_page = ?, end_page = ?
        WHERE id = ? AND source = 'physical'
        """,
        (start_time, end_time, start_page, end_page, session_id),
    )
    db_connection.commit()


def delete_physical_reading_session(db_connection: sqlite3.Connection, session_id: int) -> None:
    db_connection.execute("DELETE FROM reading_sessions WHERE id = ? AND source = 'physical'", (session_id,))
    db_connection.commit()


def _row_to_cached_session_dict(row: sqlite3.Row) -> dict:
    # Grimmory-shaped, matching api.fetch_reading_sessions_for_book's raw dicts, so stat_tiles.py
    # consumes cached and freshly fetched sessions alike.
    return {
        "id": row["grimmory_session_id"],
        "bookType": row["source"].upper(),
        "startTime": row["start_time"],
        "endTime": row["end_time"],
        "durationSeconds": row["duration_seconds"],
        "endProgress": row["end_progress"],
        "progressDelta": row["progress_delta"],
    }


# Function Name: add_cached_reading_sessions
# Description: Imports raw Grimmory sessions, skipping any already stored (even hidden ones).
# Parameters:
# - db_connection: Database connection.
# - entry_id (int): Local TBR entry these sessions belong to.
# - book_type (str): "EBOOK" or "AUDIOBOOK".
# - sessions (list[dict]): Raw Grimmory session dicts.
# Returns: None
def add_cached_reading_sessions(
    db_connection: sqlite3.Connection, entry_id: int, book_type: str, sessions: list[dict]
) -> None:
    rows = [
        (
            entry_id,
            book_type.lower(),
            session["id"],
            session.get("startTime"),
            session.get("endTime"),
            session.get("durationSeconds"),
            session.get("endProgress"),
            session.get("progressDelta"),
        )
        for session in sessions
        if session.get("id") is not None and session.get("startTime")
    ]
    if not rows:
        return
    db_connection.executemany(
        """
        INSERT OR IGNORE INTO reading_sessions
            (entry_id, source, grimmory_session_id, start_time, end_time, duration_seconds,
             end_progress, progress_delta)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    db_connection.commit()


# Function Name: list_cached_reading_sessions
# Description: Visible Grimmory sessions for one entry/edition, Grimmory-shaped.
# Parameters:
# - db_connection: Database connection.
# - entry_id (int): Local TBR entry id.
# - book_type (str): "EBOOK" or "AUDIOBOOK".
# Returns: Grimmory-shaped session dicts (list[dict]), oldest first.
def list_cached_reading_sessions(
    db_connection: sqlite3.Connection, entry_id: int, book_type: str
) -> list[dict]:
    rows = db_connection.execute(
        """
        SELECT * FROM reading_sessions
        WHERE entry_id = ? AND source = ? AND deleted_at IS NULL
        ORDER BY start_time, id
        """,
        (entry_id, book_type.lower()),
    ).fetchall()
    return [_row_to_cached_session_dict(row) for row in rows]


# Function Name: soft_delete_cached_reading_session
# Description: Hides a Grimmory session, with any fragments sharing its start time (they show as
#   one merged session); rows stay so a resync can't re-add them.
# Parameters:
# - db_connection: Database connection.
# - entry_id (int): Local TBR entry id.
# - grimmory_session_id (int): Grimmory's own session id.
# - book_type (str): "EBOOK" or "AUDIOBOOK".
# Returns: None
def soft_delete_cached_reading_session(
    db_connection: sqlite3.Connection, entry_id: int, grimmory_session_id: int, book_type: str
) -> None:
    db_connection.execute(
        """
        UPDATE reading_sessions SET deleted_at = datetime('now')
        WHERE entry_id = ? AND source = ? AND deleted_at IS NULL AND start_time = (
            SELECT start_time FROM reading_sessions
            WHERE entry_id = ? AND source = ? AND grimmory_session_id = ?
        )
        """,
        (entry_id, book_type.lower(), entry_id, book_type.lower(), grimmory_session_id),
    )
    db_connection.commit()


# Function Name: is_session_cache_final
# Description: Whether an entry's cached sessions for one book_type are complete for its current finish.
# Parameters:
# - db_connection: Database connection.
# - entry_id (int): Local TBR entry id.
# - book_type (str): "EBOOK" or "AUDIOBOOK".
# Returns: True if marked final for the entry's current finished_at (bool)
def is_session_cache_final(db_connection: sqlite3.Connection, entry_id: int, book_type: str) -> bool:
    row = db_connection.execute(
        """
        SELECT 1 FROM final_session_caches f JOIN tbr_entries e ON e.id = f.entry_id
        WHERE f.entry_id = ? AND f.book_type = ? AND f.finished_at IS e.finished_at
        """,
        (entry_id, book_type),
    ).fetchone()
    return row is not None


# Function Name: mark_session_cache_final
# Description: Records an entry's cached sessions for one book_type as complete for its current finished_at.
# Parameters:
# - db_connection: Database connection.
# - entry_id (int): Local TBR entry id.
# - book_type (str): "EBOOK" or "AUDIOBOOK".
# Returns: None
def mark_session_cache_final(db_connection: sqlite3.Connection, entry_id: int, book_type: str) -> None:
    db_connection.execute(
        """
        INSERT OR REPLACE INTO final_session_caches (entry_id, book_type, finished_at)
        SELECT id, ?, finished_at FROM tbr_entries WHERE id = ?
        """,
        (book_type, entry_id),
    )
    db_connection.commit()


# --- library_catalog / library_sync_state ---

def _row_to_library_catalog_entry(row: sqlite3.Row) -> LibraryCatalogEntry:
    return LibraryCatalogEntry(
        title=row["title"],
        isbn13=row["isbn13"],
        isbn10=row["isbn10"],
        authors=json.loads(row["authors"]) if row["authors"] else [],
        published_date=row["published_date"],
        grimmory_id=row["grimmory_id"],
        format=row["format"],
        cover_updated_on=row["cover_updated_on"],
    )


def replace_library_catalog(db_connection: sqlite3.Connection, entries: list[LibraryCatalogEntry]) -> None:
    db_connection.execute("DELETE FROM library_catalog")
    db_connection.executemany(
        """
        INSERT INTO library_catalog
            (title, isbn13, isbn10, authors, published_date, grimmory_id, format, cover_updated_on)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (e.title, e.isbn13, e.isbn10, json.dumps(e.authors), e.published_date, e.grimmory_id, e.format,
             e.cover_updated_on)
            for e in entries
        ],
    )
    db_connection.commit()


def get_library_catalog(db_connection: sqlite3.Connection) -> list[LibraryCatalogEntry]:
    rows = db_connection.execute("SELECT * FROM library_catalog").fetchall()
    return [_row_to_library_catalog_entry(r) for r in rows]


def search_library_catalog(
    db_connection: sqlite3.Connection, query: str, limit: int = 20
) -> list[LibraryCatalogEntry]:

    query = query.strip()
    if not query:
        return []
    like = f"%{query}%"
    rows = db_connection.execute(
        """
        SELECT * FROM library_catalog
        WHERE title LIKE ? COLLATE NOCASE OR authors LIKE ? COLLATE NOCASE
        ORDER BY title COLLATE NOCASE
        LIMIT ?
        """,
        (like, like, limit),
    ).fetchall()
    return [_row_to_library_catalog_entry(r) for r in rows]


# --- audiobook pairing: a book's audiobook edition, set by an admin ---


# Function Name: pair_audiobook
# Description: Makes a Grimmory audiobook the audiobook edition of the book holding an ebook,
#   moving it off any earlier pairing.
# Parameters:
# - db_connection: Database connection.
# - audiobook_grimmory_id (int): The audiobook's Grimmory book id.
# - book_id (int): Local book that holds the ebook.
# Returns: None. Raises sqlite3.IntegrityError if that book already has another audiobook.
def pair_audiobook(db_connection: sqlite3.Connection, audiobook_grimmory_id: int, book_id: int) -> None:
    try:
        db_connection.execute(
            """
            INSERT INTO editions (book_id, kind, source_id, format, manual)
            VALUES (?, 'audiobook', ?, 'AUDIOBOOK', 1)
            ON CONFLICT (source, source_id) DO UPDATE SET book_id = excluded.book_id
            """,
            (book_id, audiobook_grimmory_id),
        )
    except sqlite3.IntegrityError:
        db_connection.rollback()
        raise
    db_connection.commit()


def unpair_audiobook(db_connection: sqlite3.Connection, audiobook_grimmory_id: int) -> None:
    db_connection.execute(
        "DELETE FROM editions WHERE source = 'grimmory' AND source_id = ? AND kind = 'audiobook' AND manual = 1",
        (audiobook_grimmory_id,),
    )
    db_connection.commit()


# Function Name: unpair_book_audiobook
# Description: Removes a book's paired audiobook edition and its entries' stored listening sessions.
# Parameters:
# - db_connection: Database connection.
# - book_id (int): Local book holding the ebook.
# Returns: Ids of the book's TBR entries (list[int]), or None if it had no paired audiobook.
def unpair_book_audiobook(db_connection: sqlite3.Connection, book_id: int) -> Optional[list[int]]:
    # Only a pair: an audiobook-only book's audiobook edition is its main edition.
    deleted = db_connection.execute(
        """
        DELETE FROM editions WHERE book_id = ? AND kind = 'audiobook'
            AND EXISTS (SELECT 1 FROM editions WHERE book_id = ? AND kind = 'ebook')
        """,
        (book_id, book_id),
    ).rowcount
    if not deleted:
        return None
    entry_ids = [r[0] for r in db_connection.execute("SELECT id FROM tbr_entries WHERE book_id = ?", (book_id,))]
    for entry_id in entry_ids:
        db_connection.execute("DELETE FROM reading_sessions WHERE entry_id = ? AND source = 'audiobook'", (entry_id,))
        db_connection.execute(
            "DELETE FROM final_session_caches WHERE entry_id = ? AND book_type = 'AUDIOBOOK'", (entry_id,)
        )
    db_connection.commit()
    return entry_ids


_PAIRS_SQL = """
    SELECT a.source_id AS edition_grimmory_id, e.source_id AS ebook_grimmory_id, a.format
    FROM editions a JOIN editions e ON e.book_id = a.book_id AND e.kind = 'ebook'
    WHERE a.kind = 'audiobook'
"""


def get_audiobook_pairings(db_connection: sqlite3.Connection) -> dict[int, int]:
    """Audiobook Grimmory id -> its paired ebook's Grimmory id."""
    rows = db_connection.execute(_PAIRS_SQL).fetchall()
    return {row["edition_grimmory_id"]: row["ebook_grimmory_id"] for row in rows}


def get_linked_editions(db_connection: sqlite3.Connection) -> list[LinkedEdition]:
    rows = db_connection.execute(_PAIRS_SQL).fetchall()
    return [LinkedEdition(row["edition_grimmory_id"], row["ebook_grimmory_id"], row["format"]) for row in rows]


def get_linked_editions_for_ebook(
    db_connection: sqlite3.Connection, ebook_grimmory_id: int
) -> list[LinkedEdition]:
    rows = db_connection.execute(_PAIRS_SQL + " AND e.source_id = ?", (ebook_grimmory_id,)).fetchall()
    return [LinkedEdition(row["edition_grimmory_id"], row["ebook_grimmory_id"], row["format"]) for row in rows]


# --- settings: one key/value table for deployment-wide configuration ---


def get_setting(db_connection: sqlite3.Connection, key: str) -> Optional[str]:
    row = db_connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_settings(db_connection: sqlite3.Connection, values: dict[str, Optional[str]]) -> None:
    """Writes several settings in one transaction; a None value removes the key."""
    for key, value in values.items():
        if value is None:
            db_connection.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            db_connection.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
    db_connection.commit()


def get_library_sync_state(db_connection: sqlite3.Connection) -> Optional[LibrarySyncState]:
    synced_at = get_setting(db_connection, "catalog_sync.last_synced_at")
    error = get_setting(db_connection, "catalog_sync.last_error")
    if synced_at is None and error is None:
        return None
    return LibrarySyncState(last_synced_at=synced_at, last_error=error)


def set_library_sync_state(
    db_connection: sqlite3.Connection,
    last_synced_at: Optional[str] = None,
    last_error: Optional[str] = None,
) -> None:
    set_settings(db_connection, {"catalog_sync.last_synced_at": last_synced_at, "catalog_sync.last_error": last_error})


def get_service_account(db_connection: sqlite3.Connection) -> Optional[ServiceAccount]:
    username = get_setting(db_connection, "service_account.username")
    password = get_setting(db_connection, "service_account.password")
    if username is None and password is None:
        return None
    return ServiceAccount(username=username, password=password)


def set_service_account(db_connection: sqlite3.Connection, username: Optional[str], password: Optional[str]) -> None:
    set_settings(db_connection, {"service_account.username": username, "service_account.password": password})


def get_sync_interval_minutes(db_connection: sqlite3.Connection) -> Optional[int]:
    value = get_setting(db_connection, "catalog_sync.interval_minutes")
    return int(value) if value is not None else None


def set_sync_interval_minutes(db_connection: sqlite3.Connection, minutes: int) -> None:
    set_settings(db_connection, {"catalog_sync.interval_minutes": str(minutes)})


def get_hardcover_api_key(db_connection: sqlite3.Connection) -> Optional[str]:
    return get_setting(db_connection, "hardcover.api_key")


def set_hardcover_api_key(db_connection: sqlite3.Connection, api_key: Optional[str]) -> None:
    set_settings(db_connection, {"hardcover.api_key": api_key})


# --- goals ---

def _row_to_goal(row: sqlite3.Row) -> Goal:
    return Goal(
        id=row["id"],
        user_id=row["user_id"],
        year=row["year"],
        target_count=row["target_count"],
        created_at=row["created_at"],
    )


def get_goal(db_connection: sqlite3.Connection, user_id: int, year: int) -> Optional[Goal]:
    row = db_connection.execute(
        "SELECT * FROM goals WHERE user_id = ? AND year = ?", (user_id, year)
    ).fetchone()
    return _row_to_goal(row) if row else None


def list_goal_years(db_connection: sqlite3.Connection, user_id: int) -> list[int]:
    rows = db_connection.execute("SELECT year FROM goals WHERE user_id = ?", (user_id,)).fetchall()
    return [row["year"] for row in rows]


def upsert_goal(db_connection: sqlite3.Connection, user_id: int, year: int, target_count: int) -> Goal:
    """Creates the year's goal, or updates its target in place (progress is computed, not stored)."""
    db_connection.execute(
        """
        INSERT INTO goals (user_id, year, target_count) VALUES (?, ?, ?)
        ON CONFLICT(user_id, year) DO UPDATE SET target_count = excluded.target_count
        """,
        (user_id, year, target_count),
    )
    db_connection.commit()
    return get_goal(db_connection, user_id, year)

