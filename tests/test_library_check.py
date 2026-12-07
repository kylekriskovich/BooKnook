import datetime as dt

import httpx
import pytest

from tests.conftest import pair_audiobook
from app import migrations
from app.sources.grimmory.client import GrimmoryError
from app import library_check, models
from app.sources.grimmory import api as grimmory_api

# Captured before any test's autouse fixture (see stub_shelf_sync below) replaces these module
# attributes — the few places a test needs the *real* function instead of the default stub used
# everywhere else so unrelated tests don't need their own Grimmory shelf fakes.
_REAL_ENSURE_WANT_TO_READ_SHELF = library_check._ensure_want_to_read_shelf
_REAL_FETCH_SHELF_BOOKS = library_check.fetch_shelf_books
_REAL_ASSIGN_BOOK_SHELVES = library_check.assign_book_shelves


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=self)

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, login_payload=None, login_status=200, books_payload=None, books_status=200):
        self.login_payload = login_payload if login_payload is not None else {"accessToken": "t"}
        self.login_status = login_status
        self.books_payload = books_payload if books_payload is not None else []
        self.books_status = books_status
        self.get_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, path, json=None):
        return FakeResponse(self.login_payload, self.login_status)

    def get(self, path, params=None, headers=None):
        self.get_calls.append({"path": path, "params": params, "headers": headers})
        if "/reading-sessions/" in path:
            return FakeResponse({"content": [], "page": {"totalPages": 0}}, 200)
        return FakeResponse(self.books_payload, self.books_status)


class FakeCoverResponse:
    def __init__(self, status_code=200, content=b"fake-image-bytes", content_type="image/png"):
        self.status_code = status_code
        self.content = content
        self.headers = {"content-type": content_type}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=self)


class FakeCoverClient:
    """Just the /media/.../cover endpoint — separate from FakeClient (books list + login) since
    fetch_book_cover talks to a different path with a different response shape."""

    def __init__(self, response):
        self._response = response
        self.get_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, path, headers=None):
        self.get_calls.append({"path": path, "headers": headers})
        return self._response


class RoutingFakeClient:
    """Routes to the books-list fake or the cover fake depending on the requested path — for
    tests exercising sync_user_reading_status end-to-end, which calls both endpoints."""

    def __init__(self, books_client, cover_response):
        self._books_client = books_client
        self._cover_response = cover_response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, path, params=None, headers=None):
        if path == grimmory_api.BOOKS_PATH or "/reading-sessions/" in path:
            return self._books_client.get(path, params=params, headers=headers)
        return self._cover_response

    def post(self, path, json=None):
        return self._books_client.post(path, json=json)


class ShelfFakeClient:
    """Generic path-routed fake for the shelf endpoints (list/create shelves, shelf books,
    assign/unassign) — responses keyed by path, recording every call for assertions."""

    def __init__(self, get_responses=None, post_responses=None):
        self._get_responses = get_responses or {}
        self._post_responses = post_responses or {}
        self.get_calls = []
        self.post_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, path, headers=None):
        self.get_calls.append({"path": path, "headers": headers})
        return FakeResponse(self._get_responses.get(path, []))

    def post(self, path, json=None, headers=None):
        self.post_calls.append({"path": path, "json": json, "headers": headers})
        return FakeResponse(self._post_responses.get(path, {}))


@pytest.fixture
def covers_tmp_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(library_check, "covers_dir", lambda: str(tmp_path))
    return tmp_path


@pytest.fixture
def conn():
    connection = models.get_connection(":memory:")
    migrations.migrate(connection)
    yield connection
    connection.close()


@pytest.fixture(autouse=True)
def stub_shelf_sync(monkeypatch):
    """sync_user_reading_status's Pass 3 (Want to Read) always runs, so every test that calls it
    directly would otherwise need its own Grimmory shelf fakes even when shelf sync isn't what
    it's testing. Stub the shelf functions to no-ops by default; the "shelf sync" tests below
    override these with their own fakes via their own monkeypatch calls (last write wins)."""
    monkeypatch.setattr(library_check, "_ensure_want_to_read_shelf", lambda *a, **k: 1)
    monkeypatch.setattr(library_check, "fetch_shelf_books", lambda *a, **k: [])
    monkeypatch.setattr(library_check, "assign_book_shelves", lambda *a, **k: None)


@pytest.fixture
def configured_settings(conn, monkeypatch):
    monkeypatch.setenv("GRIMMORY_BASE_URL", "https://grimmory.example.com")
    models.set_service_account(conn, username="tbr-sync", password="hunter2")


# --- is_configured ---


def test_is_configured_false_when_unset(conn):
    assert library_check.is_configured(conn) is False


def test_is_configured_true_when_all_set(conn, configured_settings):
    assert library_check.is_configured(conn) is True


# --- fetch_catalog ---


def test_fetch_catalog_raises_when_not_configured(conn):
    with pytest.raises(GrimmoryError):
        library_check.fetch_catalog(conn)


def test_fetch_catalog_parses_books(conn, configured_settings, monkeypatch):
    books_payload = [
        {
            "id": 33,
            "metadata": {
                "title": "Dune",
                "isbn13": "9780441172719",
                "isbn10": "0441172717",
                "authors": ["Frank Herbert"],
            },
        },
        {"id": 34, "metadata": {"title": "No ISBN book"}},
        {"id": 35},
    ]
    fake_client = FakeClient(books_payload=books_payload)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    catalog = library_check.fetch_catalog(conn)

    assert len(catalog) == 3
    assert catalog[0].title == "Dune"
    assert catalog[0].isbn13 == "9780441172719"
    assert catalog[0].isbn10 == "0441172717"
    assert catalog[0].authors == ["Frank Herbert"]
    assert catalog[1].title == "No ISBN book"
    assert catalog[1].isbn13 is None
    assert catalog[1].authors == []
    assert catalog[2].title == ""
    assert fake_client.get_calls[0]["headers"] == {"Authorization": "Bearer t"}


def test_fetch_catalog_captures_format_from_primary_file(conn, configured_settings, monkeypatch):
    books_payload = [
        {"id": 33, "metadata": {"title": "Dune"}, "primaryFile": {"bookType": "EPUB"}},
        {"id": 34, "metadata": {"title": "Dune (Audiobook)"}, "primaryFile": {"bookType": "AUDIOBOOK"}},
        {"id": 35, "metadata": {"title": "No primary file"}},
    ]
    fake_client = FakeClient(books_payload=books_payload)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    catalog = library_check.fetch_catalog(conn)

    assert catalog[0].format == "EPUB"
    assert catalog[1].format == "AUDIOBOOK"
    assert catalog[2].format is None


def test_fetch_catalog_raises_on_login_failure(conn, configured_settings, monkeypatch):
    fake_client = FakeClient(login_status=401)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    with pytest.raises(GrimmoryError):
        library_check.fetch_catalog(conn)


def test_fetch_catalog_backfills_missing_cover_for_matched_local_book(
    conn, configured_settings, covers_tmp_dir, monkeypatch
):
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    books_payload = [
        {
            "id": 42,
            "metadata": {"title": "Dune", "isbn13": "9780441172719", "authors": ["Frank Herbert"]},
        }
    ]
    books_client = FakeClient(books_payload=books_payload)
    cover_response = FakeCoverResponse(content=b"png-bytes", content_type="image/png")
    routing_client = RoutingFakeClient(books_client, cover_response)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: routing_client)

    library_check.fetch_catalog(conn)

    updated = models.get_book(conn, book.id)
    assert updated.cover_url == f"/covers/{book.id}.png"
    assert updated.grimmory_book_id == 42
    assert (covers_tmp_dir / f"{book.id}.png").read_bytes() == b"png-bytes"


def test_fetch_catalog_replaces_placeholder_cover_with_real_grimmory_cover(
    conn, configured_settings, covers_tmp_dir, monkeypatch
):
    # A cover_url that isn't under /covers/ is a search-result placeholder (e.g. an Open Library
    # thumbnail stored at add time, see POST /tbr) rather than an already-downloaded Grimmory
    # cover, so it should still get replaced once the book is matched to the catalog.
    book = models.create_book(
        conn, title="Dune", author="Frank Herbert", isbn="9780441172719", cover_url="https://covers.openlibrary.org/b/id/1-M.jpg"
    )
    books_payload = [
        {
            "id": 42,
            "metadata": {"title": "Dune", "isbn13": "9780441172719", "authors": ["Frank Herbert"]},
        }
    ]
    books_client = FakeClient(books_payload=books_payload)
    cover_response = FakeCoverResponse(content=b"png-bytes", content_type="image/png")
    routing_client = RoutingFakeClient(books_client, cover_response)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: routing_client)

    library_check.fetch_catalog(conn)

    updated = models.get_book(conn, book.id)
    assert updated.cover_url == f"/covers/{book.id}.png"
    assert updated.grimmory_book_id == 42


def test_fetch_catalog_skips_cover_download_when_local_cover_already_downloaded(
    conn, configured_settings, covers_tmp_dir, monkeypatch
):
    book = models.create_book(
        conn, title="Dune", author="Frank Herbert", isbn="9780441172719", cover_url="/covers/existing.jpg"
    )
    books_payload = [
        {
            "id": 42,
            "metadata": {"title": "Dune", "isbn13": "9780441172719", "authors": ["Frank Herbert"]},
        }
    ]
    books_client = FakeClient(books_payload=books_payload)
    routing_client = RoutingFakeClient(books_client, FakeCoverResponse())
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: routing_client)

    library_check.fetch_catalog(conn)

    updated = models.get_book(conn, book.id)
    assert updated.cover_url == "/covers/existing.jpg"  # unchanged - already a local Grimmory cover
    assert updated.grimmory_book_id == 42  # still set even though the cover download was skipped


def test_fetch_catalog_manual_pin_wins_over_conflicting_fuzzy_match(
    conn, configured_settings, covers_tmp_dir, monkeypatch
):
    # This book's title/author would fuzzy-match Grimmory book 42 below (exact title match, first
    # in the catalog), but it's pinned to book 99 instead - the pin must win.
    book = models.create_book(conn, title="Dune", author="Frank Herbert")
    models.set_book_grimmory_id(conn, book.id, 99, manual=True)
    books_payload = [
        {"id": 42, "metadata": {"title": "Dune", "authors": ["Frank Herbert"]}},
        {"id": 99, "metadata": {"title": "Dune: Deluxe Edition", "authors": ["Frank Herbert"]}},
    ]
    books_client = FakeClient(books_payload=books_payload)
    routing_client = RoutingFakeClient(books_client, FakeCoverResponse())
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: routing_client)

    library_check.fetch_catalog(conn)

    assert models.get_book(conn, book.id).grimmory_book_id == 99


# --- check_ownership ---


def _catalog_entry(title="Dune", isbn13="9780441172719", isbn10="0441172717", authors=None, grimmory_id=None):
    return models.LibraryCatalogEntry(
        title=title, isbn13=isbn13, isbn10=isbn10, authors=authors or ["Frank Herbert"],
        grimmory_id=grimmory_id,
    )


# --- resolve_catalog_match / find_owning_book_id ---


def test_resolve_catalog_match_prefers_manual_pin_over_fuzzy_match():
    catalog = [_catalog_entry(title="Dune", grimmory_id=42)]
    # Title/author don't fuzzy-match anything in the catalog at all.
    book = models.Book(
        id=1, title="Some Totally Different Title", author="Nobody", isbn=None, cover_url=None,
        manual_match_grimmory_id=42,
    )

    match = library_check.resolve_catalog_match(book, catalog)

    assert match is not None and match.grimmory_id == 42


def test_resolve_catalog_match_falls_back_to_fuzzy_when_no_pin():
    catalog = [_catalog_entry(title="Dune", grimmory_id=42)]
    book = models.Book(id=1, title="Dune", author="Frank Herbert", isbn=None, cover_url=None)

    match = library_check.resolve_catalog_match(book, catalog)

    assert match is not None and match.grimmory_id == 42


def test_resolve_catalog_match_pin_missing_from_catalog_returns_none():
    catalog = [_catalog_entry(title="Dune", grimmory_id=42)]
    book = models.Book(
        id=1, title="Dune", author="Frank Herbert", isbn=None, cover_url=None,
        manual_match_grimmory_id=99,
    )

    assert library_check.resolve_catalog_match(book, catalog) is None


def test_resolve_catalog_match_trusts_known_grimmory_book_id_over_fuzzy_scan():
    catalog = [_catalog_entry(title="Dune", grimmory_id=42)]
    # Title/author don't fuzzy-match anything in the catalog - only the known id can find it.
    book = models.Book(
        id=1, title="Some Totally Different Title", author="Nobody", isbn=None, cover_url=None,
        grimmory_book_id=42,
    )

    match = library_check.resolve_catalog_match(book, catalog)

    assert match is not None and match.grimmory_id == 42


def test_resolve_catalog_match_manual_pin_wins_over_grimmory_book_id():
    catalog = [
        _catalog_entry(title="Dune", grimmory_id=42),
        _catalog_entry(title="Dune Messiah", grimmory_id=43),
    ]
    book = models.Book(
        id=1, title="Dune", author="Frank Herbert", isbn=None, cover_url=None,
        grimmory_book_id=42, manual_match_grimmory_id=43,
    )

    match = library_check.resolve_catalog_match(book, catalog)

    assert match is not None and match.grimmory_id == 43


def test_resolve_catalog_match_falls_back_to_fuzzy_when_known_id_no_longer_resolves():
    catalog = [_catalog_entry(title="Dune", grimmory_id=42)]
    # grimmory_book_id=99 isn't in the (fresh) catalog anymore - falls through to a real re-match
    # instead of reporting unowned, so a re-uploaded/re-ided book is still found.
    book = models.Book(
        id=1, title="Dune", author="Frank Herbert", isbn=None, cover_url=None,
        grimmory_book_id=99,
    )

    match = library_check.resolve_catalog_match(book, catalog)

    assert match is not None and match.grimmory_id == 42


def test_find_owning_book_id_detects_manual_pin_conflict(conn):
    # Compares against each book's own persisted claim, not a freshly-loaded catalog list, so no
    # library_catalog seeding is needed here (see find_owning_book_id's docstring).
    owner = models.create_book(conn, title="Some Other Title")
    models.set_book_grimmory_id(conn, owner.id, 42, manual=True)

    assert library_check.find_owning_book_id(conn, 42) == owner.id


def test_find_owning_book_id_detects_auto_match_conflict(conn):
    owner = models.create_book(conn, title="Dune", author="Frank Herbert")
    models.set_book_grimmory_id(conn, owner.id, 42)

    assert library_check.find_owning_book_id(conn, 42) == owner.id


def test_find_owning_book_id_manual_pin_takes_precedence_over_grimmory_book_id(conn):
    # A book could in principle have a stale grimmory_book_id from a prior auto-match alongside a
    # newer manual pin to a different target - the manual pin is the one that should count.
    owner = models.create_book(conn, title="Some Book")
    models.set_book_grimmory_id(conn, owner.id, 7)
    models.set_book_grimmory_id(conn, owner.id, 42, manual=True)

    assert library_check.find_owning_book_id(conn, 42) == owner.id
    assert library_check.find_owning_book_id(conn, 7) is None


def test_find_owning_book_id_excludes_given_book(conn):
    owner = models.create_book(conn, title="Some Other Title")
    models.set_book_grimmory_id(conn, owner.id, 42, manual=True)

    assert library_check.find_owning_book_id(conn, 42, exclude_book_id=owner.id) is None


def test_find_owning_book_id_returns_none_when_unowned(conn):
    models.create_book(conn, title="Something Else")

    assert library_check.find_owning_book_id(conn, 42) is None


def test_check_ownership_isbn_match_ignores_hyphens():
    catalog = [_catalog_entry()]
    assert library_check.check_ownership("Dune (different title)", "978-0441172719", None, catalog) is True


def test_check_ownership_fuzzy_title_author_match():
    catalog = [_catalog_entry(title="Dune")]
    assert library_check.check_ownership("Dune", None, "Frank Herbert", catalog) is True


def test_check_ownership_no_match():
    catalog = [_catalog_entry(title="Dune")]
    assert library_check.check_ownership("A Completely Different Book", None, "Some Author", catalog) is False


def test_check_ownership_title_only_requires_stricter_threshold():
    catalog = [_catalog_entry(title="Dune")]
    # Close but not exact title, no author on the TBR side at all.
    assert library_check.check_ownership("Dune Messiah", None, None, catalog) is False
    assert library_check.check_ownership("Dune", None, None, catalog) is True


# --- sync_catalog ---


def test_sync_catalog_success_updates_cache_and_state(conn, monkeypatch):
    entries = [_catalog_entry()]
    monkeypatch.setattr(library_check, "fetch_catalog", lambda conn: entries)

    library_check.sync_catalog(conn)

    cached = models.get_library_catalog(conn)
    assert len(cached) == 1
    assert cached[0].title == "Dune"

    state = models.get_library_sync_state(conn)
    assert state.last_synced_at is not None
    assert state.last_error is None


def test_sync_catalog_failure_keeps_old_catalog_and_records_error(conn, monkeypatch):
    models.replace_library_catalog(conn, [_catalog_entry()])

    def fail(conn):
        raise GrimmoryError("boom")

    monkeypatch.setattr(library_check, "fetch_catalog", fail)

    with pytest.raises(GrimmoryError):
        library_check.sync_catalog(conn)

    cached = models.get_library_catalog(conn)
    assert len(cached) == 1  # unchanged

    state = models.get_library_sync_state(conn)
    assert state.last_error == "boom"


# --- _run_sync_cycle ---


def test_run_sync_cycle_returns_poll_interval_when_unconfigured(monkeypatch):
    test_conn = models.get_connection(":memory:")
    migrations.migrate(test_conn)
    monkeypatch.setattr(library_check, "get_connection", lambda: test_conn)

    seconds = library_check._run_sync_cycle()

    assert seconds == library_check.POLL_INTERVAL_WHEN_UNCONFIGURED_SECONDS


# --- _sync_all_user_reading_status (background per-user sync) ---


def test_sync_all_user_reading_status_noop_without_base_url(conn, monkeypatch):
    monkeypatch.delenv("GRIMMORY_BASE_URL", raising=False)
    user = models.get_or_create_user(conn, "alice")
    models.set_grimmory_refresh_token(conn, user.id, "some-refresh")

    # Would raise if it tried to import/use grimmory_auth without a configured base URL.
    library_check._sync_all_user_reading_status(conn)


def test_sync_all_user_reading_status_skips_users_without_a_session(conn, monkeypatch):
    monkeypatch.setenv("GRIMMORY_BASE_URL", "https://grimmory.example.com")
    models.get_or_create_user(conn, "alice")  # no grimmory_refresh_token set

    from app.sources.grimmory import auth as grimmory_auth

    calls = []
    monkeypatch.setattr(
        grimmory_auth, "get_valid_access_token", lambda conn, u: calls.append(u.id) or "token"
    )
    monkeypatch.setattr(library_check, "sync_user_reading_status", lambda *a, **k: None)

    library_check._sync_all_user_reading_status(conn)

    assert calls == []


def test_sync_all_user_reading_status_syncs_users_with_a_session(conn, monkeypatch):
    monkeypatch.setenv("GRIMMORY_BASE_URL", "https://grimmory.example.com")
    user = models.get_or_create_user(conn, "alice")
    models.set_grimmory_refresh_token(conn, user.id, "some-refresh")

    from app.sources.grimmory import auth as grimmory_auth

    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: "fresh-access")
    synced = []
    monkeypatch.setattr(
        library_check,
        "sync_user_reading_status",
        lambda conn, user_id, base_url, access_token: synced.append((user_id, access_token)),
    )

    library_check._sync_all_user_reading_status(conn)

    assert synced == [(user.id, "fresh-access")]


def test_sync_all_user_reading_status_one_user_failure_does_not_block_others(conn, monkeypatch):
    monkeypatch.setenv("GRIMMORY_BASE_URL", "https://grimmory.example.com")
    failing_user = models.get_or_create_user(conn, "alice")
    models.set_grimmory_refresh_token(conn, failing_user.id, "refresh-a")
    ok_user = models.get_or_create_user(conn, "bob")
    models.set_grimmory_refresh_token(conn, ok_user.id, "refresh-b")

    from app.sources.grimmory import auth as grimmory_auth

    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: "fresh-access")

    def fake_sync(conn, user_id, base_url, access_token):
        if user_id == failing_user.id:
            raise GrimmoryError("boom")

    synced = []
    monkeypatch.setattr(
        library_check,
        "sync_user_reading_status",
        lambda conn, user_id, base_url, access_token: (
            fake_sync(conn, user_id, base_url, access_token) or synced.append(user_id)
        ),
    )

    library_check._sync_all_user_reading_status(conn)

    assert synced == [ok_user.id]


# --- _apply_status ---


def test_apply_status_reading_fallback_stores_full_instant_not_bare_date(conn):
    # Regression test: _apply_status used to store datetime.now(timezone.utc).date().isoformat()
    # for the "reading" started_at fallback, permanently truncating away the time-of-day/offset -
    # instant_to_local_date can no longer correct for the user's real timezone once that's gone.
    book = models.create_book(conn, title="Dune", author="Frank Herbert")
    user = models.get_or_create_user(conn, "alice")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="wanted")

    library_check._apply_status(conn, entry.id, "wanted", None, "reading", {})

    updated = models.get_tbr_entry(conn, entry.id)
    assert updated.started_at is not None
    assert "T" in updated.started_at  # a real instant, not a bare "YYYY-MM-DD"
    parsed = dt.datetime.fromisoformat(updated.started_at.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None


def test_apply_status_reading_fallback_never_clobbers_existing_started_at(conn):
    book = models.create_book(conn, title="Dune", author="Frank Herbert")
    user = models.get_or_create_user(conn, "alice")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="wanted")
    models.set_tbr_entry_started_at(conn, entry.id, "2026-01-01T00:00:00+00:00", manual=True)

    library_check._apply_status(conn, entry.id, "wanted", "2026-01-01T00:00:00+00:00", "reading", {})

    updated = models.get_tbr_entry(conn, entry.id)
    assert updated.started_at == "2026-01-01T00:00:00+00:00"


# --- sync_user_reading_status ---


def _grimmory_book(title="Dune", isbn13="9780441172719", authors=None, read_status="UNREAD", date_finished=None):
    return {
        "metadata": {"title": title, "isbn13": isbn13, "authors": authors or ["Frank Herbert"]},
        "readStatus": read_status,
        "dateFinished": date_finished,
    }


def _fake_books_client(books_payload, monkeypatch):
    fake_client = FakeClient(books_payload=books_payload)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)
    return fake_client


def test_sync_updates_matched_wanted_entry_to_reading(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.add_tbr_entry(conn, user.id, book.id)  # starts "wanted"
    _fake_books_client([_grimmory_book(read_status="READING")], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entry = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert entry.status == "reading"


def test_sync_updates_matched_entry_to_finished_with_grimmory_date(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.add_tbr_entry(conn, user.id, book.id)
    _fake_books_client(
        [_grimmory_book(read_status="READ", date_finished="2026-03-01T00:00:00Z")], monkeypatch
    )

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entry = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert entry.status == "finished"
    assert entry.finished_at == "2026-03-01T00:00:00Z"


def test_sync_captures_audiobook_progress_percent(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.add_tbr_entry(conn, user.id, book.id)
    grimmory_book = _grimmory_book(read_status="READING")
    grimmory_book["audiobookProgress"] = {"percentage": 42.5}
    _fake_books_client([grimmory_book], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entry = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert entry.audiobook_progress_percent == 42.5


def test_sync_captures_book_format_from_primary_file(conn, monkeypatch):
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.add_tbr_entry(conn, user.id, book.id)
    grimmory_book = _grimmory_book(read_status="READING")
    grimmory_book["id"] = 1
    grimmory_book["primaryFile"] = {"bookType": "EPUB"}
    _fake_books_client([grimmory_book], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entry = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert entry.book.format == "EPUB"


def test_sync_excludes_audiobook_from_new_entries(conn, monkeypatch):
    # Audiobook support is switched off (library_check.AUDIOBOOKS_ENABLED) - a Grimmory book whose
    # primaryFile is an audiobook must never be picked up as a new TBR entry.
    user = models.get_or_create_user(conn, "alice")
    grimmory_book = _grimmory_book(read_status="READING")
    grimmory_book["primaryFile"] = {"bookType": "AUDIOBOOK"}
    _fake_books_client([grimmory_book], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    assert models.list_tbr_entries_with_books(conn, user.id) == []


def test_sync_removes_already_tracked_audiobook_entry(conn, monkeypatch):
    # A book tracked before audiobook support was switched off must be dropped on the next sync
    # rather than left stale.
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.set_book_grimmory_id(conn, book.id, 7)
    models.set_book_format(conn, book.id, "AUDIOBOOK")
    models.add_tbr_entry(conn, user.id, book.id)
    _fake_books_client([], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    assert models.list_tbr_entries_with_books(conn, user.id) == []


# --- find_catalog_match: audiobooks are never a valid match target ---


def test_find_catalog_match_skips_audiobook_entries():
    catalog = [
        models.LibraryCatalogEntry(
            title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
            grimmory_id=1, format="AUDIOBOOK",
        ),
    ]
    assert library_check.find_catalog_match("Dune", None, "Frank Herbert", catalog) is None


def test_find_catalog_match_falls_back_to_non_audiobook_match():
    catalog = [
        models.LibraryCatalogEntry(
            title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
            grimmory_id=1, format="AUDIOBOOK",
        ),
        models.LibraryCatalogEntry(
            title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
            grimmory_id=2, format="EPUB",
        ),
    ]
    match = library_check.find_catalog_match("Dune", None, "Frank Herbert", catalog)
    assert match is not None
    assert match.grimmory_id == 2


# --- sync_user_reading_status: paired audiobook status merges onto its ebook ---


def test_sync_paired_audiobook_creates_ebook_entry_when_none_exists(conn, monkeypatch):
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)
    user = models.get_or_create_user(conn, "alice")
    ebook = _grimmory_book(title="Dune", read_status="UNREAD")
    ebook["id"] = 1
    ebook["primaryFile"] = {"bookType": "EPUB"}
    audiobook = _grimmory_book(title="Dune (Audiobook)", read_status="READING")
    audiobook["id"] = 2
    audiobook["primaryFile"] = {"bookType": "AUDIOBOOK"}
    pair_audiobook(conn, 2, 1)
    _fake_books_client([ebook, audiobook], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert len(entries) == 1
    assert entries[0].book.title == "Dune"
    assert entries[0].status == "reading"


def test_sync_paired_audiobook_captures_its_own_progress_percent_on_new_entry(conn, monkeypatch):
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)
    user = models.get_or_create_user(conn, "alice")
    ebook = _grimmory_book(title="Dune", read_status="UNREAD")
    ebook["id"] = 1
    ebook["primaryFile"] = {"bookType": "EPUB"}
    audiobook = _grimmory_book(title="Dune (Audiobook)", read_status="READING")
    audiobook["id"] = 2
    audiobook["primaryFile"] = {"bookType": "AUDIOBOOK"}
    audiobook["audiobookProgress"] = {"percentage": 42.5}
    pair_audiobook(conn, 2, 1)
    _fake_books_client([ebook, audiobook], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert entries[0].audiobook_progress_percent == 42.5


def test_sync_paired_audiobook_updates_progress_percent_on_existing_entry(conn, monkeypatch):
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.set_book_grimmory_id(conn, book.id, 1)
    entry = models.add_tbr_entry(conn, user.id, book.id)
    models.set_tbr_entry_status(conn, entry.id, "reading")
    ebook = _grimmory_book(title="Dune", read_status="UNREAD")
    ebook["id"] = 1
    ebook["primaryFile"] = {"bookType": "EPUB"}
    audiobook = _grimmory_book(title="Dune (Audiobook)", read_status="READING")
    audiobook["id"] = 2
    audiobook["primaryFile"] = {"bookType": "AUDIOBOOK"}
    audiobook["audiobookProgress"] = {"percentage": 77.0}
    pair_audiobook(conn, 2, 1)
    _fake_books_client([ebook, audiobook], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert entries[0].audiobook_progress_percent == 77.0


def test_sync_paired_audiobook_upgrades_existing_wanted_entry_to_finished(conn, monkeypatch):
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)
    # The paired-edition write-back has its own dedicated tests below; stub it out here so this
    # test only exercises the status-sync mechanic.
    monkeypatch.setattr(library_check, "_push_paired_edition_finished", lambda *a, **k: None)
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.set_book_grimmory_id(conn, book.id, 1)
    models.add_tbr_entry(conn, user.id, book.id)  # starts "wanted"
    ebook = _grimmory_book(title="Dune", read_status="UNREAD")
    ebook["id"] = 1
    ebook["primaryFile"] = {"bookType": "EPUB"}
    audiobook = _grimmory_book(
        title="Dune (Audiobook)", read_status="READ", date_finished="2026-03-01T00:00:00Z"
    )
    audiobook["id"] = 2
    audiobook["primaryFile"] = {"bookType": "AUDIOBOOK"}
    pair_audiobook(conn, 2, 1)
    _fake_books_client([ebook, audiobook], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entry = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert entry.status == "finished"
    assert entry.finished_at == "2026-03-01T00:00:00Z"


def test_sync_paired_audiobook_does_not_downgrade_finished_entry(conn, monkeypatch):
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.set_book_grimmory_id(conn, book.id, 1)
    entry = models.add_tbr_entry(conn, user.id, book.id)
    models.set_tbr_entry_status(conn, entry.id, "finished", "2026-01-01T00:00:00Z")
    ebook = _grimmory_book(title="Dune", read_status="UNREAD")
    ebook["id"] = 1
    ebook["primaryFile"] = {"bookType": "EPUB"}
    audiobook = _grimmory_book(title="Dune (Audiobook)", read_status="READING")
    audiobook["id"] = 2
    audiobook["primaryFile"] = {"bookType": "AUDIOBOOK"}
    pair_audiobook(conn, 2, 1)
    _fake_books_client([ebook, audiobook], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entry_after = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert entry_after.status == "finished"
    assert entry_after.finished_at == "2026-01-01T00:00:00Z"


def test_sync_paired_audiobook_tie_keeps_ebooks_own_finished_at(conn, monkeypatch):
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)
    # Ebook and audiobook both READ, with different dateFinished values - the ebook's own data,
    # applied first, must win; the audiobook's later call is a no-op since the entry is already
    # "finished".
    monkeypatch.setattr(library_check, "_push_paired_edition_finished", lambda *a, **k: None)
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.set_book_grimmory_id(conn, book.id, 1)
    models.add_tbr_entry(conn, user.id, book.id)  # starts "wanted"
    ebook = _grimmory_book(title="Dune", read_status="READ", date_finished="2026-01-01T00:00:00Z")
    ebook["id"] = 1
    ebook["primaryFile"] = {"bookType": "EPUB"}
    audiobook = _grimmory_book(
        title="Dune (Audiobook)", read_status="READ", date_finished="2026-05-01T00:00:00Z"
    )
    audiobook["id"] = 2
    audiobook["primaryFile"] = {"bookType": "AUDIOBOOK"}
    pair_audiobook(conn, 2, 1)
    _fake_books_client([ebook, audiobook], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entry = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert entry.status == "finished"
    assert entry.finished_at == "2026-01-01T00:00:00Z"


class FullSyncFakeClient:
    """Routes every GET Pass 1/2 + the paired-edition write-back can make during one sync:
    the user's book list, a single-book fetch (for bookFileId), and paginated reading sessions."""

    def __init__(self, books_payload, book_payloads_by_id, sessions_by_id):
        self._books_payload = books_payload
        self._book_payloads_by_id = book_payloads_by_id
        self._sessions_by_id = sessions_by_id

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, path, params=None, headers=None):
        if path == grimmory_api.BOOKS_PATH:
            return FakeResponse(self._books_payload)
        if params is not None:  # paginated reading-sessions endpoint
            book_id = int(path.rsplit("/", 1)[-1])
            sessions = self._sessions_by_id.get(book_id, [])
            return FakeResponse({"content": sessions, "page": {"totalPages": 1}})
        book_id = int(path.rsplit("/", 1)[-1])  # single-book endpoint
        return FakeResponse(self._book_payloads_by_id[book_id])


def test_sync_ebook_finishing_pushes_paired_audiobook_to_100_percent(conn, monkeypatch):
    # End-to-end: ebook transitions to "finished" in Pass 1 -> _push_paired_edition_finished
    # fires for its paired audiobook (app.models.linked_editions), which the ebook<->audiobook
    # direction reads instead of the deprecated audiobook_pairings dict.
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.set_book_grimmory_id(conn, book.id, 1)
    pair_audiobook(conn, 2, 1)
    models.add_tbr_entry(conn, user.id, book.id)  # starts "wanted"

    ebook = _grimmory_book(title="Dune", read_status="READ", date_finished="2026-01-01T00:00:00Z")
    ebook["id"] = 1
    ebook["primaryFile"] = {"bookType": "EPUB"}

    fake_client = FullSyncFakeClient(
        books_payload=[ebook],
        book_payloads_by_id={2: {"id": 2, "primaryFile": {"id": 99}}},
        sessions_by_id={2: [{"id": 501, "startTime": "2026-01-01T00:00:00Z"}]},
    )
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)
    posted = []
    monkeypatch.setattr(
        library_check,
        "update_book_progress_percent",
        lambda base_url, token, book_id, file_id, percent: posted.append(
            {"bookId": book_id, "fileProgress": {"bookFileId": file_id, "progressPercent": percent}}
        ),
    )

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entry = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert entry.status == "finished"
    assert posted == [{"bookId": 2, "fileProgress": {"bookFileId": 99, "progressPercent": 100.0}}]
    assert len(models.list_cached_reading_sessions(conn, entry.id, "AUDIOBOOK")) == 1


def test_sync_unpaired_audiobook_reading_has_no_effect(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    ebook = _grimmory_book(title="Dune", read_status="UNREAD")
    ebook["id"] = 1
    ebook["primaryFile"] = {"bookType": "EPUB"}
    audiobook = _grimmory_book(title="Dune (Audiobook)", read_status="READING")
    audiobook["id"] = 2
    audiobook["primaryFile"] = {"bookType": "AUDIOBOOK"}
    # No models.set_audiobook_pairing call - audiobook stays unpaired.
    _fake_books_client([ebook, audiobook], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    assert models.list_tbr_entries_with_books(conn, user.id) == []


def test_sync_leaves_audiobook_progress_percent_none_for_non_audiobooks(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.add_tbr_entry(conn, user.id, book.id)
    _fake_books_client([_grimmory_book(read_status="READING")], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entry = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert entry.audiobook_progress_percent is None


def test_sync_matches_by_grimmory_book_id_despite_drifted_metadata(conn, monkeypatch):
    # Regression test for GitHub issue #22: Pass 1's fuzzy title/isbn/author match could silently
    # fail once Grimmory's metadata drifted, so Pass 2 treated an already-known book as new and
    # duplicated it. A book with a known grimmory_book_id must be matched by that id directly.
    user = models.get_or_create_user(conn, "alice")
    # Local cover already set so Pass 1 doesn't attempt a cover download - not the point of this
    # test (see test_shelf_sync_unassigns_book_that_transitions_off_wanted_this_sync for that path).
    book = models.create_book(
        conn,
        title="Dungeon Crawler Carl",
        author="Matt Dinniman",
        isbn="9780000000001",
        cover_url="/covers/existing.jpg",
    )
    models.set_book_grimmory_id(conn, book.id, 400)
    models.add_tbr_entry(conn, user.id, book.id)  # starts "wanted"
    # Not the point of this test — without the grimmory_book_id-first fix, Pass 2 would otherwise
    # attempt a real cover download for the wrongly-created duplicate book, which isn't mocked here.
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)

    # Grimmory's response for the same book id now has a different isbn and an added author -
    # different enough that fuzzy title+author matching alone would miss it (author_score for
    # "Matt Dinniman" vs "Matt Dinniman, Will Staehle" falls below AUTHOR_MATCH_THRESHOLD).
    _fake_books_client(
        [
            {
                "id": 400,
                "metadata": {
                    "title": "Dungeon Crawler Carl",
                    "isbn13": "9780000000002",
                    "authors": ["Matt Dinniman", "Will Staehle"],
                },
                "readStatus": "READING",
            }
        ],
        monkeypatch,
    )

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert len(entries) == 1
    assert entries[0].status == "reading"
    assert entries[0].book.id == book.id


def test_sync_dedupes_grimmory_response_containing_the_same_book_id_twice(conn, monkeypatch):
    # Regression test: Grimmory's GET /api/v1/books has been observed to repeat the same book id
    # within one response; books_by_grimmory_id.setdefault only records the first occurrence, so
    # the repeat looked unmatched and got duplicated. The fetched list must be deduped by
    # grimmory id before matching runs.
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(
        conn, title="Dungeon Crawler Carl", author="Matt Dinniman", cover_url="/covers/existing.jpg"
    )
    models.set_book_grimmory_id(conn, book.id, 400)
    models.add_tbr_entry(conn, user.id, book.id)  # starts "wanted"
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)

    grimmory_book = {
        "id": 400,
        "metadata": {"title": "Dungeon Crawler Carl", "authors": ["Matt Dinniman"]},
        "readStatus": "READING",
    }
    _fake_books_client([grimmory_book, dict(grimmory_book)], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert len(entries) == 1
    assert entries[0].status == "reading"
    assert entries[0].book.id == book.id


def test_sync_never_downgrades_finished_entry(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="finished")
    models.set_tbr_entry_status(conn, entry.id, "finished", "2026-01-01T00:00:00Z")
    # Ambiguous/re-read status shouldn't pull an already-finished book back to reading.
    _fake_books_client([_grimmory_book(read_status="READING")], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    updated = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert updated.status == "finished"


def test_sync_moves_reading_entry_to_abandoned_keeping_sessions(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.add_physical_reading_session(conn, entry.id, "2026-01-01T10:00:00Z", "2026-01-01T11:00:00Z", 0, 40)
    _fake_books_client([_grimmory_book(read_status="ABANDONED")], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    updated = models.get_tbr_entry(conn, entry.id)
    assert updated.status == "abandoned"
    assert updated.finished_at is not None  # when it was abandoned: the end of its calendar span
    assert len(models.list_physical_reading_sessions(conn, entry.id)) == 1


def test_sync_treats_wont_read_as_abandoned(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    _fake_books_client([_grimmory_book(read_status="WONT_READ")], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    assert models.get_tbr_entry(conn, entry.id).status == "abandoned"


def test_sync_abandoned_entry_returns_to_reading_when_resumed(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    _fake_books_client([_grimmory_book(read_status="ABANDONED")], monkeypatch)
    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    _fake_books_client([_grimmory_book(read_status="READING")], monkeypatch)
    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    updated = models.get_tbr_entry(conn, entry.id)
    assert updated.status == "reading"
    assert updated.finished_at is None
    assert len(models.list_tbr_entries_with_books(conn, user.id)) == 1


def test_sync_never_reimports_an_abandoned_book_removed_by_hand(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    _fake_books_client([_grimmory_book(read_status="ABANDONED")], monkeypatch)
    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")
    models.remove_tbr_entry(conn, entry.id)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    assert models.list_tbr_entries_with_books(conn, user.id) == []


def test_sync_leaves_wanted_entry_alone_when_abandoned(conn, monkeypatch):
    # Only removes an entry that's actually "reading" — an unstarted "wanted" book isn't affected
    # just because Grimmory has some unrelated abandoned status recorded for it.
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.add_tbr_entry(conn, user.id, book.id)  # "wanted"
    _fake_books_client([_grimmory_book(read_status="ABANDONED")], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert len(entries) == 1
    assert entries[0].status == "wanted"


def test_sync_leaves_reading_entry_alone_on_paused(conn, monkeypatch):
    # PAUSED is genuinely ambiguous (might resume) — unlike ABANDONED/WONT_READ, stays untouched.
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.add_tbr_entry(conn, user.id, book.id, status="reading")
    _fake_books_client([_grimmory_book(read_status="PAUSED")], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert len(entries) == 1
    assert entries[0].status == "reading"


def test_sync_imports_unmatched_reading_book(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    # No pre-existing tbr_entries at all — this book was never search-added.
    _fake_books_client([_grimmory_book(title="Dune", read_status="READING")], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert len(entries) == 1
    assert entries[0].status == "reading"
    assert entries[0].book.title == "Dune"
    assert entries[0].book.author == "Frank Herbert"
    assert entries[0].book.isbn == "9780441172719"


def test_sync_imports_unmatched_finished_book_with_fallback_date(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    _fake_books_client([_grimmory_book(title="Dune", read_status="READ", date_finished=None)], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert entries[0].status == "finished"
    assert entries[0].finished_at is not None  # fell back to "now" since Grimmory gave no date


def test_sync_ignores_books_with_unmapped_read_status(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    _fake_books_client([_grimmory_book(title="Dune", read_status="UNREAD")], monkeypatch)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    assert models.list_tbr_entries_with_books(conn, user.id) == []


# --- fetch_book_cover / _maybe_download_cover ---


def test_fetch_book_cover_returns_bytes_and_content_type(monkeypatch):
    response = FakeCoverResponse(content=b"png-bytes", content_type="image/png")
    fake_client = FakeCoverClient(response)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    result = library_check.fetch_book_cover("https://grimmory.example.com", "token", 42)

    assert result == (b"png-bytes", "image/png")
    assert fake_client.get_calls[0]["path"] == "/api/v1/media/book/42/cover"
    assert fake_client.get_calls[0]["headers"] == {"Authorization": "Bearer token"}


def test_fetch_book_cover_returns_none_on_404(monkeypatch):
    fake_client = FakeCoverClient(FakeCoverResponse(status_code=404))
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    assert library_check.fetch_book_cover("https://grimmory.example.com", "token", 42) is None


def test_fetch_book_cover_returns_none_on_server_error(monkeypatch):
    fake_client = FakeCoverClient(FakeCoverResponse(status_code=500))
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    assert library_check.fetch_book_cover("https://grimmory.example.com", "token", 42) is None


def test_fetch_book_cover_returns_none_on_network_error(monkeypatch):
    class RaisingClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, path, headers=None):
            raise httpx.ConnectError("boom")

    monkeypatch.setattr(httpx, "Client", lambda *a, **k: RaisingClient())

    assert library_check.fetch_book_cover("https://grimmory.example.com", "token", 42) is None


def test_maybe_download_cover_saves_file_and_sets_cover_url(conn, covers_tmp_dir, monkeypatch):
    book = models.create_book(conn, title="Dune", author="Frank Herbert")
    fake_client = FakeCoverClient(FakeCoverResponse(content=b"png-bytes", content_type="image/png"))
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    library_check._maybe_download_cover(conn, "https://grimmory.example.com", "token", book.id, 42)

    updated = models.get_book(conn, book.id)
    assert updated.cover_url == f"/covers/{book.id}.png"
    saved = covers_tmp_dir / f"{book.id}.png"
    assert saved.read_bytes() == b"png-bytes"


def test_maybe_download_cover_noop_when_no_grimmory_id(conn, covers_tmp_dir, monkeypatch):
    book = models.create_book(conn, title="Dune", author="Frank Herbert")

    def fail_if_called(*a, **k):
        raise AssertionError("should not make an HTTP call with no grimmory_book_id")

    monkeypatch.setattr(httpx, "Client", fail_if_called)

    library_check._maybe_download_cover(conn, "https://grimmory.example.com", "token", book.id, None)

    assert models.get_book(conn, book.id).cover_url is None


# --- download_cover_for_book ---


def test_download_cover_for_book_logs_in_and_downloads(conn, configured_settings, covers_tmp_dir, monkeypatch):
    book = models.create_book(conn, title="Dune", author="Frank Herbert")
    books_client = FakeClient()
    cover_response = FakeCoverResponse(content=b"png-bytes", content_type="image/png")
    routing_client = RoutingFakeClient(books_client, cover_response)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: routing_client)

    library_check.download_cover_for_book(conn, book.id, 42)

    updated = models.get_book(conn, book.id)
    assert updated.cover_url == f"/covers/{book.id}.png"
    assert (covers_tmp_dir / f"{book.id}.png").read_bytes() == b"png-bytes"


def test_download_cover_for_book_noop_when_not_configured(conn, covers_tmp_dir, monkeypatch):
    book = models.create_book(conn, title="Dune", author="Frank Herbert")

    def fail_if_called(*a, **k):
        raise AssertionError("should not make an HTTP call when unconfigured")

    monkeypatch.setattr(httpx, "Client", fail_if_called)

    library_check.download_cover_for_book(conn, book.id, 42)

    assert models.get_book(conn, book.id).cover_url is None


def test_download_cover_for_book_noop_on_login_failure(conn, configured_settings, covers_tmp_dir, monkeypatch):
    book = models.create_book(conn, title="Dune", author="Frank Herbert")
    fake_client = FakeClient(login_status=401)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    library_check.download_cover_for_book(conn, book.id, 42)

    assert models.get_book(conn, book.id).cover_url is None


def test_sync_downloads_cover_for_imported_book(conn, covers_tmp_dir, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    books_payload = [
        {
            "id": 42,
            "metadata": {"title": "Dune", "isbn13": "9780441172719", "authors": ["Frank Herbert"]},
            "readStatus": "READING",
        }
    ]
    books_client = FakeClient(books_payload=books_payload)
    cover_response = FakeCoverResponse(content=b"png-bytes", content_type="image/png")
    routing_client = RoutingFakeClient(books_client, cover_response)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: routing_client)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert len(entries) == 1
    assert entries[0].book.cover_url == f"/covers/{entries[0].book.id}.png"
    assert (covers_tmp_dir / f"{entries[0].book.id}.png").read_bytes() == b"png-bytes"


def test_sync_replaces_placeholder_cover_with_real_grimmory_cover(conn, covers_tmp_dir, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(
        conn, title="Dune", author="Frank Herbert", isbn="9780441172719", cover_url="https://covers.openlibrary.org/b/id/1-M.jpg"
    )
    models.add_tbr_entry(conn, user.id, book.id)
    books_payload = [
        {
            "id": 42,
            "metadata": {"title": "Dune", "isbn13": "9780441172719", "authors": ["Frank Herbert"]},
            "readStatus": "READING",
        }
    ]
    books_client = FakeClient(books_payload=books_payload)
    cover_response = FakeCoverResponse(content=b"png-bytes", content_type="image/png")
    routing_client = RoutingFakeClient(books_client, cover_response)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: routing_client)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert entries[0].book.cover_url == f"/covers/{book.id}.png"


def test_sync_skips_cover_download_when_local_cover_already_downloaded(conn, covers_tmp_dir, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(
        conn, title="Dune", author="Frank Herbert", isbn="9780441172719", cover_url="/covers/existing.jpg"
    )
    models.add_tbr_entry(conn, user.id, book.id)
    books_payload = [
        {
            "id": 42,
            "metadata": {"title": "Dune", "isbn13": "9780441172719", "authors": ["Frank Herbert"]},
            "readStatus": "READING",
        }
    ]
    books_client = FakeClient(books_payload=books_payload)
    routing_client = RoutingFakeClient(books_client, FakeCoverResponse())
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: routing_client)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert entries[0].book.cover_url == "/covers/existing.jpg"  # unchanged - already a local Grimmory cover


# --- fetch_reading_sessions_for_book ---


class PaginatedFakeClient:
    """Fakes Grimmory's actual nested Page response shape ({"content": [...], "page":
    {"totalPages": N, ...}}) - a flat-shape assumption here previously let a real pagination bug
    (truncating a 118-session book to 100) pass undetected. Returns a different page of content
    per requested `page` param."""

    def __init__(self, pages: list[list[dict]]):
        self._pages = pages
        self.get_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, path, params=None, headers=None):
        self.get_calls.append({"path": path, "params": params, "headers": headers})
        page_num = params["page"]
        return FakeResponse(
            {
                "content": self._pages[page_num],
                "page": {
                    "size": len(self._pages[page_num]),
                    "number": page_num,
                    "totalElements": sum(len(p) for p in self._pages),
                    "totalPages": len(self._pages),
                },
            }
        )


def test_fetch_reading_sessions_for_book_single_page(monkeypatch):
    fake_client = PaginatedFakeClient([[{"id": 1}, {"id": 2}]])
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    sessions = library_check.fetch_reading_sessions_for_book(
        "https://grimmory.example.com", "token", 42
    )

    assert sessions == [{"id": 1}, {"id": 2}]
    assert len(fake_client.get_calls) == 1
    assert fake_client.get_calls[0]["params"] == {"page": 0, "size": 100}
    assert fake_client.get_calls[0]["headers"] == {"Authorization": "Bearer token"}


def test_fetch_reading_sessions_for_book_walks_all_pages(monkeypatch):
    fake_client = PaginatedFakeClient([[{"id": 1}], [{"id": 2}], [{"id": 3}]])
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    sessions = library_check.fetch_reading_sessions_for_book(
        "https://grimmory.example.com", "token", 42
    )

    assert sessions == [{"id": 1}, {"id": 2}, {"id": 3}]
    assert len(fake_client.get_calls) == 3


def test_fetch_reading_sessions_for_book_empty(monkeypatch):
    fake_client = PaginatedFakeClient([[]])
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    sessions = library_check.fetch_reading_sessions_for_book(
        "https://grimmory.example.com", "token", 42
    )

    assert sessions == []


def test_fetch_reading_sessions_for_book_raises_on_http_failure(monkeypatch):
    class FailingClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, path, params=None, headers=None):
            return FakeResponse({}, status_code=500)

    monkeypatch.setattr(httpx, "Client", lambda *a, **k: FailingClient())

    with pytest.raises(GrimmoryError):
        library_check.fetch_reading_sessions_for_book("https://grimmory.example.com", "token", 42)


# --- get_or_fetch_reading_sessions ---


def _entry(conn):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert")
    return models.add_tbr_entry(conn, user.id, book.id)


def _finish(conn, entry, finished_at="2026-01-02T00:00:00Z"):
    models.set_tbr_entry_status(conn, entry.id, "finished", finished_at)


def test_get_or_fetch_reading_sessions_uses_cache_without_calling_grimmory_when_finished(conn, monkeypatch):
    entry = _entry(conn)
    _finish(conn, entry)
    models.add_cached_reading_sessions(
        conn, entry.id, "EBOOK", [{"id": 1, "startTime": "2026-01-01T00:00:00Z"}]
    )
    models.mark_session_cache_final(conn, entry.id, "EBOOK")

    def _boom(*a, **k):
        raise AssertionError("must not call Grimmory when the cache is already warm")

    monkeypatch.setattr(library_check, "fetch_reading_sessions_for_book", _boom)

    sessions = library_check.get_or_fetch_reading_sessions(
        conn, entry.id, "finished", "EBOOK", "https://grimmory.example.com", "token", 42
    )
    assert len(sessions) == 1
    assert sessions[0]["startTime"] == "2026-01-01T00:00:00Z"


def test_get_or_fetch_reading_sessions_backfills_once_when_finished_but_cache_empty(conn, monkeypatch):
    entry = _entry(conn)
    _finish(conn, entry)
    fake_client = PaginatedFakeClient([[{"id": 1, "startTime": "2026-01-01T00:00:00Z"}]])
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    sessions = library_check.get_or_fetch_reading_sessions(
        conn, entry.id, "finished", "EBOOK", "https://grimmory.example.com", "token", 42
    )
    assert len(sessions) == 1
    assert len(fake_client.get_calls) == 1  # the one-time backfill

    # Second read must come from the now-warm cache, no further Grimmory call.
    monkeypatch.setattr(
        library_check, "fetch_reading_sessions_for_book",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("cache should be warm now")),
    )
    again = library_check.get_or_fetch_reading_sessions(
        conn, entry.id, "finished", "EBOOK", "https://grimmory.example.com", "token", 42
    )
    assert len(again) == 1


def test_get_or_fetch_reading_sessions_refetches_partial_cache_from_before_finish(conn, monkeypatch):
    # Regression: a cache filled mid-read used to be trusted forever once the entry finished,
    # dropping every later session (Network Effect stuck at 31%).
    entry = _entry(conn)
    models.add_cached_reading_sessions(
        conn, entry.id, "EBOOK", [{"id": 1, "startTime": "2026-01-01T00:00:00Z"}]
    )
    _finish(conn, entry)
    monkeypatch.setattr(
        library_check, "fetch_reading_sessions_for_book",
        lambda *a, **k: [
            {"id": 1, "startTime": "2026-01-01T00:00:00Z"},
            {"id": 2, "startTime": "2026-01-02T00:00:00Z"},
        ],
    )

    library_check.get_or_fetch_reading_sessions(
        conn, entry.id, "finished", "EBOOK", "https://grimmory.example.com", "token", 42
    )

    assert len(models.list_cached_reading_sessions(conn, entry.id, "EBOOK")) == 2
    assert models.is_session_cache_final(conn, entry.id, "EBOOK")


def test_get_or_fetch_reading_sessions_keeps_fetching_until_finish_settles(conn, monkeypatch):
    entry = _entry(conn)
    _finish(conn, entry, dt.datetime.now(dt.timezone.utc).isoformat())
    calls = []
    monkeypatch.setattr(
        library_check, "fetch_reading_sessions_for_book",
        lambda *a, **k: calls.append(1) or [{"id": 1, "startTime": "2026-01-01T00:00:00Z"}],
    )

    for _ in range(2):
        library_check.get_or_fetch_reading_sessions(
            conn, entry.id, "finished", "EBOOK", "https://grimmory.example.com", "token", 42
        )

    assert len(calls) == 2
    assert not models.is_session_cache_final(conn, entry.id, "EBOOK")


def test_get_or_fetch_reading_sessions_refetches_after_finish_date_changes(conn, monkeypatch):
    # A re-read (or edited finish date) invalidates the earlier final marker.
    entry = _entry(conn)
    _finish(conn, entry)
    models.mark_session_cache_final(conn, entry.id, "EBOOK")
    _finish(conn, entry, "2026-03-01T00:00:00Z")
    calls = []
    monkeypatch.setattr(
        library_check, "fetch_reading_sessions_for_book", lambda *a, **k: calls.append(1) or []
    )

    library_check.get_or_fetch_reading_sessions(
        conn, entry.id, "finished", "EBOOK", "https://grimmory.example.com", "token", 42
    )

    assert len(calls) == 1
    assert models.is_session_cache_final(conn, entry.id, "EBOOK")


def test_get_or_fetch_reading_sessions_final_marker_is_per_book_type(conn, monkeypatch):
    entry = _entry(conn)
    _finish(conn, entry)
    models.mark_session_cache_final(conn, entry.id, "EBOOK")

    assert models.is_session_cache_final(conn, entry.id, "EBOOK")
    assert not models.is_session_cache_final(conn, entry.id, "AUDIOBOOK")


def test_get_or_fetch_reading_sessions_always_live_fetches_and_upserts_when_reading(conn, monkeypatch):
    entry = _entry(conn)
    fake_client = PaginatedFakeClient([[{"id": 1, "startTime": "2026-01-01T00:00:00Z"}]])
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    library_check.get_or_fetch_reading_sessions(
        conn, entry.id, "reading", "EBOOK", "https://grimmory.example.com", "token", 42
    )
    library_check.get_or_fetch_reading_sessions(
        conn, entry.id, "reading", "EBOOK", "https://grimmory.example.com", "token", 42
    )

    assert len(fake_client.get_calls) == 2  # live every time, not just the first
    assert len(models.list_cached_reading_sessions(conn, entry.id, "EBOOK")) == 1  # deduped


# --- fetch_book ---


def test_fetch_book_returns_payload(monkeypatch):
    class BookFakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, path, headers=None):
            assert path == "/api/v1/books/42"
            return FakeResponse({"id": 42, "primaryFile": {"id": 99}})

    monkeypatch.setattr(httpx, "Client", lambda *a, **k: BookFakeClient())

    book = library_check.fetch_book("https://grimmory.example.com", "token", 42)
    assert book["primaryFile"]["id"] == 99


# --- _push_paired_edition_finished ---


class BookAndSessionsFakeClient:
    """Routes GET by path prefix - the single-book fetch vs. the paginated sessions fetch."""

    def __init__(self, book_payload, session_pages):
        self._book_payload = book_payload
        self._session_pages = session_pages
        self.get_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, path, params=None, headers=None):
        self.get_calls.append({"path": path, "params": params})
        if params is not None:  # the paginated reading-sessions endpoint
            page_num = params["page"]
            return FakeResponse(
                {"content": self._session_pages[page_num], "page": {"totalPages": len(self._session_pages)}}
            )
        return FakeResponse(self._book_payload)


def test_push_paired_edition_finished_pushes_progress_and_caches_sessions(conn, monkeypatch):
    entry = _entry(conn)
    fake_client = BookAndSessionsFakeClient(
        book_payload={"id": 42, "primaryFile": {"id": 99}},
        session_pages=[[{"id": 1, "startTime": "2026-01-01T00:00:00Z"}]],
    )
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)
    posted = []
    monkeypatch.setattr(
        library_check,
        "update_book_progress_percent",
        lambda base_url, token, book_id, file_id, percent: posted.append(
            {"json": {"bookId": book_id, "fileProgress": {"bookFileId": file_id, "progressPercent": percent}}}
        ),
    )

    library_check._push_paired_edition_finished(
        conn, "https://grimmory.example.com", "token", entry.id, 42, "AUDIOBOOK"
    )

    assert len(posted) == 1
    assert posted[0]["json"] == {
        "bookId": 42,
        "fileProgress": {"bookFileId": 99, "progressPercent": 100.0},
    }
    assert len(models.list_cached_reading_sessions(conn, entry.id, "AUDIOBOOK")) == 1


def test_push_paired_edition_finished_is_best_effort_on_failure(conn, monkeypatch):
    entry = _entry(conn)

    class FailingClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, path, params=None, headers=None):
            return FakeResponse({}, status_code=500)

    monkeypatch.setattr(httpx, "Client", lambda *a, **k: FailingClient())

    # Must not raise - callers (sync_user_reading_status) rely on this being swallowed.
    library_check._push_paired_edition_finished(
        conn, "https://grimmory.example.com", "token", entry.id, 42, "AUDIOBOOK"
    )


# --- list_own_shelves / get_or_create_shelf_by_name / fetch_shelf_books / assign_book_shelves ---

SHELF_BASE_URL = "https://grimmory.example.com"


def test_list_own_shelves_filters_to_own_user(monkeypatch):
    shelves = [
        {"id": 1, "name": "Want to Read", "userId": 7},
        {"id": 2, "name": "Public Faves", "userId": 99},
    ]
    fake_client = ShelfFakeClient(get_responses={grimmory_api.SHELVES_PATH: shelves})
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    result = library_check.list_own_shelves(SHELF_BASE_URL, "token", own_grimmory_user_id=7)

    assert result == [{"id": 1, "name": "Want to Read", "userId": 7}]


def test_list_own_shelves_raises_on_http_failure(monkeypatch):
    class FailingClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, path, headers=None):
            return FakeResponse({}, status_code=500)

    monkeypatch.setattr(httpx, "Client", lambda *a, **k: FailingClient())

    with pytest.raises(GrimmoryError):
        library_check.list_own_shelves(SHELF_BASE_URL, "token", 7)


def test_get_or_create_shelf_by_name_returns_existing_match_without_posting(monkeypatch):
    shelves = [{"id": 1, "name": "Want to Read", "userId": 7}]
    fake_client = ShelfFakeClient(get_responses={grimmory_api.SHELVES_PATH: shelves})
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    shelf_id = library_check.get_or_create_shelf_by_name(SHELF_BASE_URL, "token", 7, "Want to Read")

    assert shelf_id == 1
    assert fake_client.post_calls == []


def test_get_or_create_shelf_by_name_matches_existing_shelf_case_insensitively(monkeypatch):
    # Regression test: a differently-cased shelf ("Want To Read" vs the default "Want to Read")
    # must still be found by the initial GET - a Python `==` name comparison and Grimmory's own
    # case-insensitive collation used to disagree here, permanently blocking the sync.
    shelves = [{"id": 1, "name": "Want To Read", "userId": 7}]
    fake_client = ShelfFakeClient(get_responses={grimmory_api.SHELVES_PATH: shelves})
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    shelf_id = library_check.get_or_create_shelf_by_name(SHELF_BASE_URL, "token", 7, "Want to Read")

    assert shelf_id == 1
    assert fake_client.post_calls == []


def test_get_or_create_shelf_by_name_adopts_differently_cased_shelf_after_409(monkeypatch):
    # Regression test: the initial GET sees a stale/incomplete list, the POST 409s on Grimmory's
    # case-insensitive collation, and only the 409-retry GET returns the differently-cased shelf -
    # that retry must still recognize it rather than looping forever.
    class RacyCasedShelfClient:
        def __init__(self):
            self.get_call_count = 0
            self.post_calls = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, path, headers=None):
            self.get_call_count += 1
            shelves = [] if self.get_call_count == 1 else [{"id": 1, "name": "Want To Read", "userId": 7}]
            return FakeResponse(shelves)

        def post(self, path, json=None, headers=None):
            self.post_calls.append({"path": path, "json": json})
            return FakeResponse({}, status_code=409)

    fake_client = RacyCasedShelfClient()
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    shelf_id = library_check.get_or_create_shelf_by_name(SHELF_BASE_URL, "token", 7, "Want to Read")

    assert shelf_id == 1
    assert fake_client.get_call_count == 2


def test_get_or_create_shelf_by_name_creates_when_missing(monkeypatch):
    fake_client = ShelfFakeClient(
        get_responses={grimmory_api.SHELVES_PATH: []},
        post_responses={grimmory_api.SHELVES_PATH: {"id": 55, "name": "Want to Read"}},
    )
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    shelf_id = library_check.get_or_create_shelf_by_name(SHELF_BASE_URL, "token", 7, "Want to Read")

    assert shelf_id == 55
    assert fake_client.post_calls[0]["json"] == {"name": "Want to Read", "publicShelf": False}


def test_get_or_create_shelf_by_name_ignores_name_match_missing_an_id(monkeypatch):
    # A malformed name-matching entry (no "id") must not be treated as a real match - it should
    # fall through to creating a fresh shelf instead of raising a bare KeyError.
    shelves = [{"name": "Want to Read", "userId": 7}]
    fake_client = ShelfFakeClient(
        get_responses={grimmory_api.SHELVES_PATH: shelves},
        post_responses={grimmory_api.SHELVES_PATH: {"id": 55, "name": "Want to Read"}},
    )
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    shelf_id = library_check.get_or_create_shelf_by_name(SHELF_BASE_URL, "token", 7, "Want to Read")

    assert shelf_id == 55
    assert len(fake_client.post_calls) == 1


def test_get_or_create_shelf_by_name_raises_when_created_shelf_has_no_id(monkeypatch):
    fake_client = ShelfFakeClient(
        get_responses={grimmory_api.SHELVES_PATH: []},
        post_responses={grimmory_api.SHELVES_PATH: {"name": "Want to Read"}},
    )
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    with pytest.raises(GrimmoryError):
        library_check.get_or_create_shelf_by_name(SHELF_BASE_URL, "token", 7, "Want to Read")


def test_get_or_create_shelf_by_name_adopts_shelf_created_by_a_concurrent_sync(monkeypatch):
    # Regression test: the manual sync trigger and the periodic background loop can both reach
    # this function for the same user at once - whichever POSTs second gets Grimmory's 409
    # SHELF_ALREADY_EXISTS, which must be adopted, not surfaced as a sync failure.
    class RacyShelfClient:
        def __init__(self):
            self.get_call_count = 0
            self.post_calls = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, path, headers=None):
            self.get_call_count += 1
            # First GET (before the POST) sees nothing yet; the second GET (after losing the
            # create race) sees the shelf the other sync already created.
            shelves = [] if self.get_call_count == 1 else [{"id": 77, "name": "Want to Read", "userId": 7}]
            return FakeResponse(shelves)

        def post(self, path, json=None, headers=None):
            self.post_calls.append({"path": path, "json": json})
            return FakeResponse({}, status_code=409)

    fake_client = RacyShelfClient()
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    shelf_id = library_check.get_or_create_shelf_by_name(SHELF_BASE_URL, "token", 7, "Want to Read")

    assert shelf_id == 77
    assert len(fake_client.post_calls) == 1
    assert fake_client.get_call_count == 2


def test_fetch_shelf_books_returns_payload(monkeypatch):
    books = [{"id": 42, "metadata": {"title": "Dune"}}]
    fake_client = ShelfFakeClient(
        get_responses={grimmory_api.SHELF_BOOKS_PATH.format(shelf_id=9): books}
    )
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    # fetch_shelf_books itself is what's under test here — the autouse stub_shelf_sync fixture
    # only stubs it for sync_user_reading_status's own callers, not tests exercising it directly.
    assert _REAL_FETCH_SHELF_BOOKS(SHELF_BASE_URL, "token", 9) == books


def test_assign_book_shelves_noop_when_no_book_ids(monkeypatch):
    fake_client = ShelfFakeClient()
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    _REAL_ASSIGN_BOOK_SHELVES(SHELF_BASE_URL, "token", set())

    assert fake_client.post_calls == []


def test_assign_book_shelves_posts_expected_body(monkeypatch):
    fake_client = ShelfFakeClient()
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake_client)

    _REAL_ASSIGN_BOOK_SHELVES(
        SHELF_BASE_URL, "token", {1, 2}, shelves_to_assign={10}, shelves_to_unassign={20}
    )

    call = fake_client.post_calls[0]
    assert call["path"] == grimmory_api.BOOKS_SHELVES_PATH
    assert set(call["json"]["bookIds"]) == {1, 2}
    assert call["json"]["shelvesToAssign"] == [10]
    assert call["json"]["shelvesToUnassign"] == [20]


def test_assign_book_shelves_raises_on_http_failure(monkeypatch):
    class FailingClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, path, json=None, headers=None):
            return FakeResponse({}, status_code=500)

    monkeypatch.setattr(httpx, "Client", lambda *a, **k: FailingClient())

    with pytest.raises(GrimmoryError):
        _REAL_ASSIGN_BOOK_SHELVES(SHELF_BASE_URL, "token", {1})


# --- sync_user_reading_status: shelf sync (Pass 3 Want to Read / Pass 4 Sync to Device) ---


def _record_assign_calls(monkeypatch, calls):
    def fake_assign(base_url, access_token, book_ids, shelves_to_assign=frozenset(), shelves_to_unassign=frozenset()):
        calls.append(
            {
                "book_ids": set(book_ids),
                "assign": set(shelves_to_assign),
                "unassign": set(shelves_to_unassign),
            }
        )

    monkeypatch.setattr(library_check, "assign_book_shelves", fake_assign)


def test_shelf_sync_lazy_creation_skipped_when_shelf_id_already_set(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    models.set_want_to_read_shelf_id(conn, user.id, 555)
    monkeypatch.setattr(
        library_check, "_ensure_want_to_read_shelf", _REAL_ENSURE_WANT_TO_READ_SHELF
    )
    _fake_books_client([], monkeypatch)
    monkeypatch.setattr(library_check, "fetch_shelf_books", lambda *a, **k: [])
    monkeypatch.setattr(library_check, "assign_book_shelves", lambda *a, **k: None)

    def fail_get_or_create(*a, **k):
        raise AssertionError("shelf id already resolved, must not be re-created")

    monkeypatch.setattr(library_check, "get_or_create_shelf_by_name", fail_get_or_create)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")


def test_shelf_sync_assigns_wanted_in_library_book_not_yet_on_shelf(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.set_book_grimmory_id(conn, book.id, 42)
    models.add_tbr_entry(conn, user.id, book.id)  # status "wanted"
    _fake_books_client([], monkeypatch)
    monkeypatch.setattr(library_check, "fetch_shelf_books", lambda *a, **k: [])
    assign_calls = []
    _record_assign_calls(monkeypatch, assign_calls)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    call = next(c for c in assign_calls if c["assign"] == {1})
    assert call["book_ids"] == {42}
    assert call["unassign"] == set()


def test_shelf_sync_unassigns_book_that_transitions_off_wanted_this_sync(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    # Local cover already set so Pass 1 doesn't attempt a cover download for this entry — that's
    # covered separately by the existing cover-download tests, not the point of this test.
    book = models.create_book(
        conn, title="Dune", author="Frank Herbert", isbn="9780441172719", cover_url="/covers/existing.jpg"
    )
    models.set_book_grimmory_id(conn, book.id, 42)
    models.add_tbr_entry(conn, user.id, book.id)  # status "wanted"
    # Real Grimmory book payloads always include "id" - matters here since Pass 1's
    # _sync_book_metadata always overwrites books.grimmory_book_id from this payload.
    _fake_books_client(
        [
            {
                "id": 42,
                "metadata": {"title": "Dune", "isbn13": "9780441172719", "authors": ["Frank Herbert"]},
                "readStatus": "READING",
            }
        ],
        monkeypatch,
    )
    # Simulate the book already sitting on the Want to Read shelf from a prior sync.
    monkeypatch.setattr(
        library_check, "fetch_shelf_books", lambda *a, **k: [{"id": 42, "metadata": {"title": "Dune"}}]
    )
    assign_calls = []
    _record_assign_calls(monkeypatch, assign_calls)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entry = models.list_tbr_entries_with_books(conn, user.id)[0]
    assert entry.status == "reading"
    call = next(c for c in assign_calls if c["unassign"] == {1})
    assert call["book_ids"] == {42}


def test_shelf_sync_pulls_in_unknown_shelf_book_without_duplicating_known_match(
    conn, covers_tmp_dir, monkeypatch
):
    user = models.get_or_create_user(conn, "alice")
    # Already-known entry, currently "reading" and present on the shelf too — pull-in must not
    # duplicate or downgrade it.
    known_book = models.create_book(conn, title="Dune", author="Frank Herbert", isbn="9780441172719")
    models.set_book_grimmory_id(conn, known_book.id, 42)
    known_entry = models.add_tbr_entry(conn, user.id, known_book.id)
    models.set_tbr_entry_status(conn, known_entry.id, "reading")

    # The pulled-in book (id 99) has no local cover yet, so Pass 3's pull-in triggers a real cover
    # download — route it through a proper fake cover response rather than the plain books-list
    # fake, matching the existing test_sync_downloads_cover_for_imported_book pattern.
    books_client = FakeClient(books_payload=[])
    routing_client = RoutingFakeClient(books_client, FakeCoverResponse())
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: routing_client)
    shelf_books = [
        {"id": 42, "metadata": {"title": "Dune", "isbn13": "9780441172719", "authors": ["Frank Herbert"]}},
        {
            "id": 99,
            "metadata": {
                "title": "Project Hail Mary",
                "isbn13": "9780593135204",
                "authors": ["Andy Weir"],
            },
        },
    ]
    monkeypatch.setattr(library_check, "fetch_shelf_books", lambda *a, **k: shelf_books)
    monkeypatch.setattr(library_check, "assign_book_shelves", lambda *a, **k: None)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    entries = models.list_tbr_entries_with_books(conn, user.id)
    assert len(entries) == 2
    known = next(e for e in entries if e.book.grimmory_book_id == 42)
    assert known.status == "reading"  # not downgraded/duplicated
    pulled_in = next(e for e in entries if e.book.grimmory_book_id == 99)
    assert pulled_in.status == "wanted"
    assert pulled_in.book.title == "Project Hail Mary"


def test_shelf_sync_device_shelf_skipped_when_disabled(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")  # sync_to_device_enabled defaults to False
    _fake_books_client([], monkeypatch)
    monkeypatch.setattr(library_check, "fetch_shelf_books", lambda *a, **k: [])
    monkeypatch.setattr(library_check, "assign_book_shelves", lambda *a, **k: None)

    def fail_ensure_device_shelf(*a, **k):
        raise AssertionError("sync_to_device shelf should not be resolved when disabled")

    monkeypatch.setattr(library_check, "_ensure_sync_to_device_shelf", fail_ensure_device_shelf)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")


def test_shelf_sync_device_shelf_assigns_all_in_library_statuses_never_unassigns(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    models.set_sync_to_device_enabled(conn, user.id, True)

    wanted_book = models.create_book(conn, title="Dune", isbn="9780441172719")
    models.set_book_grimmory_id(conn, wanted_book.id, 1)
    models.add_tbr_entry(conn, user.id, wanted_book.id)  # wanted

    finished_book = models.create_book(conn, title="Hyperion", isbn="9780553283686")
    models.set_book_grimmory_id(conn, finished_book.id, 2)
    finished_entry = models.add_tbr_entry(conn, user.id, finished_book.id)
    models.set_tbr_entry_status(conn, finished_entry.id, "finished")

    _fake_books_client([], monkeypatch)
    monkeypatch.setattr(library_check, "fetch_shelf_books", lambda *a, **k: [])
    monkeypatch.setattr(library_check, "_ensure_sync_to_device_shelf", lambda *a, **k: 2)
    assign_calls = []
    _record_assign_calls(monkeypatch, assign_calls)

    library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")

    device_call = next(c for c in assign_calls if c["assign"] == {2})
    assert device_call["book_ids"] == {1, 2}
    assert device_call["unassign"] == set()


def test_shelf_sync_failure_propagates_uncaught(conn, monkeypatch):
    user = models.get_or_create_user(conn, "alice")
    _fake_books_client([], monkeypatch)

    def raise_unavailable(*a, **k):
        raise GrimmoryError("shelf api down")

    monkeypatch.setattr(library_check, "fetch_shelf_books", raise_unavailable)

    with pytest.raises(GrimmoryError):
        library_check.sync_user_reading_status(conn, user.id, "https://grimmory.example.com", "token")


def test_sync_user_reading_status_raises_when_user_deleted_mid_sync(conn, monkeypatch):
    # Regression test: user_id no longer resolving to a row (e.g. deleted between the caller
    # loading it and this running) must surface as LibraryCheckUnavailable - the exception type
    # every caller already catches - not an AttributeError from a later `user.*` read.
    with pytest.raises(GrimmoryError):
        library_check.sync_user_reading_status(conn, 999999, "https://grimmory.example.com", "token")


def test_is_configured_false_without_grimmory_base_url_env(conn, configured_settings, monkeypatch):
    # The sync account's address comes only from GRIMMORY_BASE_URL now.
    monkeypatch.delenv("GRIMMORY_BASE_URL")

    assert library_check.is_configured(conn) is False


def test_sync_reuses_the_local_book_for_a_grimmory_book_instead_of_copying_it(conn, monkeypatch):
    # Issue #22: a book with no ISBN used to get a fresh local copy on every unmatched sync.
    monkeypatch.setattr(library_check, "_maybe_download_cover", lambda *a, **k: None)
    alice = models.get_or_create_user(conn, "alice")
    bob = models.get_or_create_user(conn, "bob")
    book = models.create_book(conn, title="Project Hail Mary")
    models.set_book_grimmory_id(conn, book.id, 249)
    models.add_tbr_entry(conn, alice.id, book.id)
    grimmory_book = _grimmory_book(title="Project Hail Mary (Unabridged)", isbn13=None, read_status="READING")
    grimmory_book["id"] = 249
    _fake_books_client([grimmory_book], monkeypatch)

    library_check.sync_user_reading_status(conn, bob.id, "https://grimmory.example.com", "token")

    assert [e.book.id for e in models.list_tbr_entries_with_books(conn, bob.id)] == [book.id]
    assert len(models.list_books(conn)) == 1
