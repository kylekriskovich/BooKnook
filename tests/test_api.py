"""Tests for the /api/* JSON routes — see CLAUDE.md for the overall architecture.

`client` fixture: per-test SQLite via TBR_DB_PATH, Grimmory calls monkeypatched rather than
hitting the network.
"""

from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import pair_audiobook
from app import migrations
from app.sources.grimmory.client import GrimmoryError
from app import dates, hardcover, library_check, main, models
from app.sources.grimmory import api as grimmory_api, auth as grimmory_auth
from app.deps import COOKIE_NAME, sign_session_cookie
from app.main import app
from app.routes import search as search_routes
from app.metadata import SearchResult


# --- _resolve_log_level_name ---


def test_resolve_log_level_name_accepts_known_level():
    assert main._resolve_log_level_name("DEBUG") == "DEBUG"


def test_resolve_log_level_name_falls_back_to_info_on_typo():
    # Regression test: logging.basicConfig(level=...) raises ValueError and crashes the app at
    # import time on an unrecognized string - a typo'd TBR_LOG_LEVEL must not take the app down.
    assert main._resolve_log_level_name("WARNNIG") == "INFO"


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test.db")
    monkeypatch.setenv("TBR_DB_PATH", db_path)
    monkeypatch.setenv("TBR_SECRET_KEY", "test-secret")
    monkeypatch.setenv(grimmory_auth.GRIMMORY_BASE_URL_ENV, "https://grimmory.example.com")
    monkeypatch.setattr(library_check, "sync_user_reading_status", lambda *a, **k: None)
    conn = models.get_connection(db_path)
    migrations.migrate(conn)
    conn.close()
    return TestClient(app)


def _make_user(name="Alice"):
    conn = models.get_connection()
    user = models.get_or_create_user(conn, name)
    conn.close()
    return user


def _set_pace(conn, entry_id, pages_per_day, today):
    """Ledger rows giving a pace of pages_per_day over the default last-90-days window."""
    from app.domain.ledger import LedgerDay
    models.replace_daily_reading(conn, entry_id, [LedgerDay(today, pages_per_day * 90, 0)])


def _sync_sessions(user_id):
    """What sync's last pass does: fetch each entry's sessions and recompute it."""
    conn = models.get_connection()
    for entry in models.list_tbr_entries_with_books(conn, user_id):
        if entry.status != "wanted":
            library_check.refresh_entry_sessions(conn, entry, "https://grimmory.example.com", "access-token")
    conn.close()


def _logged_in_client(client):
    user = _make_user()
    client.cookies.set(COOKIE_NAME, sign_session_cookie(user.id))
    return user


@pytest.fixture
def as_admin(client, monkeypatch):
    """Signs `client` in as TBR_ADMIN_USERNAME, the only account allowed into /api/admin/*."""
    monkeypatch.setenv("TBR_ADMIN_USERNAME", "Admin")
    admin = _make_user("Admin")
    client.cookies.set(COOKIE_NAME, sign_session_cookie(admin.id))
    return admin


# --- auth ---


def test_api_me_returns_null_when_anonymous(client):
    response = client.get("/api/me")
    assert response.status_code == 200
    assert response.json() is None


def test_api_home_requires_login_returns_401_not_a_redirect(client):
    response = client.get("/api/home", follow_redirects=False)
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}


def test_api_login_success_sets_cookie_and_returns_me(client, monkeypatch):
    monkeypatch.setattr(
        grimmory_auth, "login", lambda username, password: ("fake-token", "fake-refresh", 7200)
    )

    response = client.post("/api/login", json={"username": "Alice", "password": "hunter2"})

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "Alice"
    assert body["onboarded"] is False
    assert response.cookies.get(COOKIE_NAME) is not None

    me = client.get("/api/me").json()
    assert me == body


def test_api_login_caches_access_token_so_book_detail_skips_refresh(client, monkeypatch):
    # Regression test: get_valid_access_token used to call Grimmory's refresh endpoint
    # unconditionally on every call, including the very first page a user opens right after
    # logging in - even though login() had just handed back a perfectly good, unused access
    # token. api_login now caches it (see grimmory_auth.cache_access_token) so this doesn't happen.
    monkeypatch.setattr(
        grimmory_auth, "login", lambda username, password: ("fresh-access", "fake-refresh", 7200)
    )
    refresh_calls = []
    monkeypatch.setattr(
        grimmory_auth,
        "refresh",
        lambda base_url, refresh_token: refresh_calls.append(1) or ("x", "y", 7200),
    )

    login_body = client.post("/api/login", json={"username": "Alice", "password": "hunter2"}).json()

    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.set_book_grimmory_id(conn, book.id, 42)
    entry = models.add_tbr_entry(conn, login_body["id"], book.id, status="reading")
    conn.close()

    monkeypatch.setattr(library_check, "fetch_reading_sessions_for_book", lambda *a, **k: [])

    response = client.get(f"/api/book/{entry.id}")

    assert response.status_code == 200
    assert refresh_calls == []


def test_api_login_invalid_credentials_returns_401(client, monkeypatch):
    def fail(username, password):
        raise grimmory_auth.GrimmoryLoginError("Invalid username or password")

    monkeypatch.setattr(grimmory_auth, "login", fail)

    response = client.post("/api/login", json={"username": "Alice", "password": "wrong"})

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid username or password"
    assert response.cookies.get(COOKIE_NAME) is None


def test_api_me_reflects_admin_flag(client, monkeypatch):
    monkeypatch.setenv("TBR_ADMIN_USERNAME", "Alice")
    _logged_in_client(client)

    response = client.get("/api/me")

    assert response.status_code == 200
    assert response.json()["is_admin"] is True


def test_api_logout_clears_cookie(client):
    _logged_in_client(client)
    response = client.post("/api/logout")
    assert response.status_code == 204
    # Matches test_main.py's test_logout_clears_cookie — check the response's own Set-Cookie
    # rather than a follow-up request; httpx's TestClient cookie jar doesn't always apply an
    # expired-cookie deletion to its persistent jar for later requests in this test environment.
    assert response.cookies.get(COOKIE_NAME) is None


# --- home / shelves ---


def test_api_home_lists_shelves(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune", author="Frank Herbert")
    models.add_tbr_entry(conn, user.id, book.id)
    conn.close()

    response = client.get("/api/home")

    assert response.status_code == 200
    shelves = {shelf["status"]: shelf for shelf in response.json()["shelves"]}
    assert [e["book"]["title"] for e in shelves["wanted"]["entries"]] == ["Dune"]
    assert shelves["reading"]["entries"] == []
    assert shelves["finished"]["entries"] == []


def test_api_home_entry_flags_paired_audiobook_availability(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    models.set_service_account(conn, username="tbr-sync", password="hunter2")
    paired_book = models.create_book(conn, title="Dune", author="Frank Herbert")
    models.add_tbr_entry(conn, user.id, paired_book.id)
    unpaired_book = models.create_book(conn, title="Project Hail Mary", author="Andy Weir")
    models.add_tbr_entry(conn, user.id, unpaired_book.id)
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=1, format="EPUB",
            ),
            models.LibraryCatalogEntry(
                title="Project Hail Mary", isbn13=None, isbn10=None, authors=["Andy Weir"],
                grimmory_id=2, format="EPUB",
            ),
        ],
    )
    # has_paired_audiobook reads linked_editions (not the legacy audiobook_pairings table) -
    # see app/routes/shelves.py:_tbr_entries_for_user.
    pair_audiobook(conn, 99, 1)
    conn.close()

    response = client.get("/api/home")

    entries = {
        e["book"]["title"]: e["has_paired_audiobook"]
        for shelf in response.json()["shelves"] for e in shelf["entries"]
    }
    assert entries["Dune"] is True
    assert entries["Project Hail Mary"] is False


def test_api_home_reflects_manual_match_even_when_fuzzy_match_would_fail(client, monkeypatch):
    # _tbr_entries_for_user must use resolve_catalog_match (honors manual_match_grimmory_id), not
    # find_catalog_match alone - otherwise a book only owned via manual match never shows as owned
    # on the user's own Home/Shelf pages even though the admin "In Library" view already does.
    _configure_library_check()
    user = _logged_in_client(client)
    monkeypatch.setenv("TBR_ADMIN_USERNAME", user.name)
    conn = models.get_connection()
    book = models.create_book(conn, title="My Local Title", author="Some Author")
    models.add_tbr_entry(conn, user.id, book.id)
    models.replace_library_catalog(
        conn,
        [models.LibraryCatalogEntry(
            title="Completely Different Catalog Title", isbn13=None, isbn10=None,
            authors=["Someone Else"], grimmory_id=42,
        )],
    )
    conn.close()

    assert client.post(f"/api/admin/books/{book.id}/match", json={"grimmory_id": 42}).status_code == 204

    response = client.get("/api/home")
    entries = [e for shelf in response.json()["shelves"] for e in shelf["entries"]]
    assert entries[0]["owned"] is True


def test_api_home_finished_shelf_uses_client_today_not_server_utc(client, monkeypatch):
    # Regression test: on Jan 1, the server's UTC clock can still read Dec 31 of the previous year
    # for a viewer east of UTC (see app/deps.py:resolve_client_today) - the "Finished in {year}"
    # shelf must bucket by the client's year, not a stale UTC one.
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    models.set_tbr_entry_status(conn, entry.id, "finished", "2027-01-01T00:30:00+00:00")
    conn.close()
    monkeypatch.setattr(dates, "today_local", lambda zone=None: date(2026, 12, 31))

    response = client.get("/api/home", params={"today": "2027-01-01"})

    assert response.status_code == 200
    shelves = {shelf["status"]: shelf for shelf in response.json()["shelves"]}
    assert shelves["finished"]["label"] == "Finished in 2027"
    assert [e["book"]["title"] for e in shelves["finished"]["entries"]] == ["Dune"]


def test_api_shelf_rejects_unknown_status(client):
    _logged_in_client(client)
    response = client.get("/api/shelf/bogus")
    assert response.status_code == 404


def test_api_shelf_returns_matching_entries_only(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    wanted = models.create_book(conn, title="Wanted Book")
    reading = models.create_book(conn, title="Reading Book")
    models.add_tbr_entry(conn, user.id, wanted.id, status="wanted")
    models.add_tbr_entry(conn, user.id, reading.id, status="reading")
    conn.close()

    response = client.get("/api/shelf/reading")

    assert response.status_code == 200
    body = response.json()
    assert body["label"] == "Currently Reading"
    assert [e["book"]["title"] for e in body["entries"]] == ["Reading Book"]


def test_api_shelf_finished_uses_client_today_not_server_utc(client, monkeypatch):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    models.set_tbr_entry_status(conn, entry.id, "finished", "2027-01-01T00:30:00+00:00")
    conn.close()
    monkeypatch.setattr(dates, "today_local", lambda zone=None: date(2026, 12, 31))

    response = client.get("/api/shelf/finished", params={"today": "2027-01-01"})

    assert response.status_code == 200
    body = response.json()
    assert body["label"] == "Finished in 2027"
    assert [e["book"]["title"] for e in body["entries"]] == ["Dune"]


def test_api_shelf_wanted_includes_predicted_month_from_reading_pace(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    pace_book = models.create_book(conn, title="Pace Setter")
    pace_entry = models.add_tbr_entry(conn, user.id, pace_book.id)
    models.set_tbr_entry_status(conn, pace_entry.id, "finished", "2026-01-01T18:00:00Z")
    _set_pace(conn, pace_entry.id, 100, date(2026, 1, 1))

    queued_book = models.create_book(conn, title="Next Up")
    models.set_book_page_count(conn, queued_book.id, 300)
    models.add_tbr_entry(conn, user.id, queued_book.id, status="wanted")
    conn.close()

    response = client.get("/api/shelf/wanted", params={"today": "2026-01-01"})

    assert response.status_code == 200
    body = response.json()
    # 300 pages / 100 pages-per-day = 3 days out from Jan 1, still within January.
    assert body["entries"][0]["predicted_month"] == "2026-01"


def test_api_shelf_wanted_predicted_month_uses_synced_progress_not_elapsed_guess(client, monkeypatch):
    user_id = _logged_in_client(client).id

    conn = models.get_connection()
    pace_book = models.create_book(conn, title="Pace Setter")
    pace_entry = models.add_tbr_entry(conn, user_id, pace_book.id)
    models.set_tbr_entry_status(conn, pace_entry.id, "finished", "2026-01-20T18:00:00Z")

    # Currently reading, started 5 days ago - the elapsed-days guess (10/day * 5 = 50 read, 150
    # remaining) would push the queue into February. Its real tracked progress (90%, only 20 pages
    # left) must win once sync has stored it.
    reading_book = models.create_book(conn, title="In Progress")
    models.set_book_page_count(conn, reading_book.id, 200)
    models.set_book_grimmory_id(conn, reading_book.id, 42)
    reading_entry = models.add_tbr_entry(conn, user_id, reading_book.id, status="reading")
    models.set_tbr_entry_started_at(conn, reading_entry.id, "2026-01-15")

    queued_book = models.create_book(conn, title="Next Up")
    models.set_book_page_count(conn, queued_book.id, 10)
    models.add_tbr_entry(conn, user_id, queued_book.id, status="wanted")
    conn.close()

    monkeypatch.setattr(
        library_check,
        "fetch_reading_sessions_for_book",
        lambda *a, **k: [{"id": 901, "startTime": "2026-01-19T00:00:00Z", "endProgress": 90.0}],
    )
    _sync_sessions(user_id)  # sync stores the reading entry's real progress
    conn = models.get_connection()
    _set_pace(conn, pace_entry.id, 10, date(2026, 1, 20))
    conn.close()

    response = client.get("/api/shelf/wanted", params={"today": "2026-01-20"})

    assert response.status_code == 200
    body = response.json()
    assert body["entries"][0]["predicted_month"] == "2026-01"


def test_api_shelf_wanted_predicted_month_is_none_without_finished_book_history(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Next Up")
    models.add_tbr_entry(conn, user.id, book.id, status="wanted")
    conn.close()

    response = client.get("/api/shelf/wanted", params={"today": "2026-01-01"})

    assert response.status_code == 200
    body = response.json()
    assert body["entries"][0]["predicted_month"] is None


def test_api_home_wanted_shelf_omits_predicted_month(client):
    # predicted_month is only ever computed for GET /api/shelf/wanted, not the Home page's shelf
    # previews - confirms to_entry_out's default keeps Home's wanted preview marker-free.
    user = _logged_in_client(client)
    conn = models.get_connection()
    pace_book = models.create_book(conn, title="Pace Setter")
    models.set_book_page_count(conn, pace_book.id, 100)
    pace_entry = models.add_tbr_entry(conn, user.id, pace_book.id)
    models.set_tbr_entry_started_at(conn, pace_entry.id, "2026-01-01")
    models.set_tbr_entry_status(conn, pace_entry.id, "finished", "2026-01-01T18:00:00Z")

    queued_book = models.create_book(conn, title="Next Up")
    models.set_book_page_count(conn, queued_book.id, 300)
    models.add_tbr_entry(conn, user.id, queued_book.id, status="wanted")
    conn.close()

    response = client.get("/api/home", params={"today": "2026-01-01"})

    assert response.status_code == 200
    shelves = {shelf["status"]: shelf for shelf in response.json()["shelves"]}
    assert shelves["wanted"]["entries"][0]["predicted_month"] is None


# --- onboarding ---


def test_api_onboarding_sets_goal_and_marks_onboarded(client):
    user = _logged_in_client(client)

    response = client.post("/api/onboarding", params={"today": "2026-12-07"}, json={"target_count": 24})

    assert response.status_code == 200
    assert response.json()["onboarded"] is True
    conn = models.get_connection()
    goal = models.get_goal(conn, user.id, 2026)
    conn.close()
    assert goal.target_count == 24


def test_api_onboarding_without_target_count_still_marks_onboarded(client):
    _logged_in_client(client)
    response = client.post("/api/onboarding", json={})
    assert response.status_code == 200
    assert response.json()["onboarded"] is True


# --- tbr entries ---


def test_api_add_to_tbr_creates_book_and_entry(client):
    user = _logged_in_client(client)

    response = client.post(
        "/api/tbr", json={"title": "Dune", "author": "Frank Herbert", "isbn": "9780441172719"}
    )

    assert response.status_code == 201
    body = response.json()
    assert body["book"]["title"] == "Dune"
    assert body["status"] == "wanted"

    conn = models.get_connection()
    entries = models.list_tbr_entries_with_books(conn, user.id)
    conn.close()
    assert len(entries) == 1


def test_api_add_to_tbr_downloads_real_cover_even_when_search_gave_a_placeholder(client, monkeypatch):
    # Regression test: a search result almost always carries a placeholder cover_url (e.g. an
    # Open Library thumbnail), which used to suppress the immediate Grimmory cover download
    # entirely - see library_check._has_local_cover.
    _logged_in_client(client)
    calls = []
    monkeypatch.setattr(
        library_check, "download_cover_for_book_now", lambda book_id, grimmory_id: calls.append((book_id, grimmory_id))
    )

    response = client.post(
        "/api/tbr",
        json={
            "title": "Dune",
            "author": "Frank Herbert",
            "isbn": "9780441172719",
            "cover_url": "https://covers.openlibrary.org/b/id/1-M.jpg",
            "grimmory_id": "42",
        },
    )

    assert response.status_code == 201
    book_id = response.json()["book"]["id"]
    assert calls == [(book_id, 42)]


def test_api_remove_from_tbr(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/remove")

    assert response.status_code == 204
    conn = models.get_connection()
    assert models.get_tbr_entry(conn, entry.id) is None
    conn.close()


def test_api_remove_from_tbr_unassigns_grimmory_shelf(client, monkeypatch):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.set_book_grimmory_id(conn, book.id, 42)
    models.set_want_to_read_shelf_id(conn, user.id, 7)
    entry = models.add_tbr_entry(conn, user.id, book.id)
    conn.close()

    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: "access-token")
    calls = []
    monkeypatch.setattr(
        grimmory_api,
        "assign_book_shelves",
        lambda base_url, token, book_ids, shelves_to_assign=frozenset(), shelves_to_unassign=frozenset(): calls.append(
            (book_ids, shelves_to_unassign)
        ),
    )

    response = client.post(f"/api/tbr/{entry.id}/remove")

    assert response.status_code == 204
    assert calls == [({42}, {7})]
    conn = models.get_connection()
    assert models.get_tbr_entry(conn, entry.id) is None
    conn.close()


def test_api_cannot_remove_another_users_entry(client):
    owner = _make_user("Owner")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, owner.id, book.id)
    conn.close()

    _logged_in_client(client)  # logs in as a different user ("Alice")
    response = client.post(f"/api/tbr/{entry.id}/remove")

    assert response.status_code == 204
    conn = models.get_connection()
    assert models.get_tbr_entry(conn, entry.id) is not None
    conn.close()


def test_api_cannot_remove_finished_entry(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    models.set_tbr_entry_status(conn, entry.id, "finished", "2026-01-01T00:00:00+00:00")
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/remove")

    assert response.status_code == 204
    conn = models.get_connection()
    assert models.get_tbr_entry(conn, entry.id) is not None
    conn.close()


def test_api_removes_an_abandoned_entry(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_tbr_entry_status(conn, entry.id, "abandoned", "2026-01-01T00:00:00+00:00")
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/remove")

    assert response.status_code == 204
    conn = models.get_connection()
    assert models.get_tbr_entry(conn, entry.id) is None
    conn.close()


def test_api_home_shows_abandoned_shelf_only_when_it_has_books(client):
    user = _logged_in_client(client)
    assert [s["status"] for s in client.get("/api/home").json()["shelves"]] == ["reading", "wanted", "finished"]

    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_tbr_entry_status(conn, entry.id, "abandoned", "2026-01-01T00:00:00+00:00")
    conn.close()

    shelves = client.get("/api/home").json()["shelves"]
    assert shelves[-1]["status"] == "abandoned"
    assert shelves[-1]["label"] == "Abandoned"
    assert [e["id"] for e in shelves[-1]["entries"]] == [entry.id]
    assert client.get("/api/shelf/abandoned").status_code == 200


def test_api_set_tbr_dates_requires_ownership(client):
    owner = _make_user("Owner")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, owner.id, book.id, status="reading")
    conn.close()

    _logged_in_client(client)
    response = client.post(f"/api/tbr/{entry.id}/dates", json={"started_at": "2026-01-01"})

    assert response.status_code == 404


def test_api_set_tbr_dates_marks_started_at_manual(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/dates", json={"started_at": "2026-01-01"})

    assert response.status_code == 200
    body = response.json()
    assert body["started_at"] == "2026-01-01"
    assert body["started_at_manual"] is True


def test_api_set_tbr_physical_toggles_flag(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/physical", json={"owns_physical": True})

    assert response.status_code == 200
    assert response.json()["owns_physical"] is True

    conn = models.get_connection()
    assert models.get_tbr_entry(conn, entry.id).owns_physical is True
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/physical", json={"owns_physical": False})
    assert response.status_code == 200
    assert response.json()["owns_physical"] is False


def test_api_set_tbr_physical_requires_ownership(client):
    owner = _make_user("Owner")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, owner.id, book.id)
    conn.close()

    _logged_in_client(client)
    response = client.post(f"/api/tbr/{entry.id}/physical", json={"owns_physical": True})

    assert response.status_code == 404


def test_api_set_tbr_physical_page_count(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/physical-page-count", json={"physical_page_count": 450})

    assert response.status_code == 200
    assert response.json()["physical_page_count"] == 450

    conn = models.get_connection()
    assert models.get_tbr_entry(conn, entry.id).physical_page_count == 450
    conn.close()


def test_api_set_tbr_physical_page_count_rejects_non_positive(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    conn.close()

    for bad_value in (0, -5):
        response = client.post(
            f"/api/tbr/{entry.id}/physical-page-count", json={"physical_page_count": bad_value}
        )
        assert response.status_code == 422


def test_api_set_tbr_physical_page_count_requires_ownership(client):
    owner = _make_user("Owner")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, owner.id, book.id)
    conn.close()

    _logged_in_client(client)
    response = client.post(f"/api/tbr/{entry.id}/physical-page-count", json={"physical_page_count": 450})

    assert response.status_code == 404


def test_api_add_physical_reading_session(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    conn.close()

    response = client.post(
        f"/api/tbr/{entry.id}/physical-sessions",
        json={
            "start_time": "2026-08-21T10:00:00Z",
            "end_time": "2026-08-21T11:00:00Z",
            "start_page": 0,
            "end_page": 140,
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["start_page"] == 0
    assert body["end_page"] == 140

    list_response = client.get(f"/api/tbr/{entry.id}/physical-sessions")
    assert list_response.status_code == 200
    assert len(list_response.json()) == 1


def test_api_add_physical_reading_session_requires_ownership(client):
    owner = _make_user("Owner")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, owner.id, book.id, status="reading")
    conn.close()

    _logged_in_client(client)
    response = client.post(
        f"/api/tbr/{entry.id}/physical-sessions",
        json={"start_time": "2026-08-21T10:00:00Z", "end_time": "2026-08-21T11:00:00Z", "start_page": 0, "end_page": 140},
    )

    assert response.status_code == 404


def test_api_add_physical_reading_session_rejects_end_before_start(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    conn.close()

    response = client.post(
        f"/api/tbr/{entry.id}/physical-sessions",
        json={"start_time": "2026-08-21T11:00:00Z", "end_time": "2026-08-21T10:00:00Z", "start_page": 0, "end_page": 140},
    )

    assert response.status_code == 422


def test_api_add_physical_reading_session_rejects_end_page_before_start_page(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    conn.close()

    response = client.post(
        f"/api/tbr/{entry.id}/physical-sessions",
        json={"start_time": "2026-08-21T10:00:00Z", "end_time": "2026-08-21T11:00:00Z", "start_page": 140, "end_page": 0},
    )

    assert response.status_code == 422


def test_api_add_physical_reading_session_rejects_zero_page_delta(client):
    # Same start/end page is accepted-but-invisible otherwise - never appears in any stat despite
    # having a real logged duration, so reject it outright instead.
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    conn.close()

    response = client.post(
        f"/api/tbr/{entry.id}/physical-sessions",
        json={"start_time": "2026-08-21T10:00:00Z", "end_time": "2026-08-21T11:00:00Z", "start_page": 40, "end_page": 40},
    )

    assert response.status_code == 422


def test_api_update_physical_reading_session(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    session = models.add_physical_reading_session(
        conn, entry.id, "2026-08-21T10:00:00Z", "2026-08-21T11:00:00Z", 0, 140
    )
    conn.close()

    response = client.post(
        f"/api/tbr/{entry.id}/physical-sessions/{session.id}",
        json={"start_time": "2026-08-21T10:00:00Z", "end_time": "2026-08-21T11:30:00Z", "start_page": 0, "end_page": 150},
    )

    assert response.status_code == 200
    assert response.json()["end_page"] == 150

    conn = models.get_connection()
    assert models.get_physical_reading_session(conn, session.id).end_page == 150
    conn.close()


def test_api_update_physical_reading_session_wrong_entry_404s(client):
    # A session for entry A must not be editable via entry B's path, even for the same user.
    user = _logged_in_client(client)
    conn = models.get_connection()
    book_a = models.create_book(conn, title="Dune")
    book_b = models.create_book(conn, title="Dune Messiah")
    entry_a = models.add_tbr_entry(conn, user.id, book_a.id, status="reading")
    entry_b = models.add_tbr_entry(conn, user.id, book_b.id, status="reading")
    session = models.add_physical_reading_session(
        conn, entry_a.id, "2026-08-21T10:00:00Z", "2026-08-21T11:00:00Z", 0, 140
    )
    conn.close()

    response = client.post(
        f"/api/tbr/{entry_b.id}/physical-sessions/{session.id}",
        json={"start_time": "2026-08-21T10:00:00Z", "end_time": "2026-08-21T11:00:00Z", "start_page": 0, "end_page": 140},
    )

    assert response.status_code == 404


def test_api_remove_physical_reading_session(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    session = models.add_physical_reading_session(
        conn, entry.id, "2026-08-21T10:00:00Z", "2026-08-21T11:00:00Z", 0, 140
    )
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/physical-sessions/{session.id}/remove")

    assert response.status_code == 204
    conn = models.get_connection()
    assert models.get_physical_reading_session(conn, session.id) is None
    conn.close()


def test_api_session_log_merges_and_sorts_all_sources_newest_first(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="finished")
    models.add_cached_reading_sessions(
        conn, entry.id, "EBOOK", [{"id": 1, "startTime": "2026-01-01T00:00:00Z", "endProgress": 10.0}]
    )
    models.add_cached_reading_sessions(
        conn, entry.id, "AUDIOBOOK", [{"id": 2, "startTime": "2026-02-01T00:00:00Z"}]
    )
    models.add_physical_reading_session(conn, entry.id, "2026-03-01T00:00:00Z", "2026-03-01T01:00:00Z", 0, 20)
    conn.close()

    response = client.get(f"/api/tbr/{entry.id}/sessions")

    assert response.status_code == 200
    body = response.json()
    assert [row["source"] for row in body] == ["physical", "audiobook", "ebook"]  # newest first
    assert body[2]["end_progress"] == 10.0


def test_api_session_log_computes_pages_per_source(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.set_book_page_count(conn, book.id, 400)
    entry = models.add_tbr_entry(conn, user.id, book.id, status="finished")
    models.add_cached_reading_sessions(
        conn,
        entry.id,
        "EBOOK",
        [{"id": 1, "startTime": "2026-01-01T00:00:00Z", "progressDelta": 5.0}],  # 5% of 400 = 20
    )
    models.add_cached_reading_sessions(
        conn, entry.id, "AUDIOBOOK", [{"id": 2, "startTime": "2026-02-01T00:00:00Z", "durationSeconds": 300}]
    )
    models.add_physical_reading_session(conn, entry.id, "2026-03-01T00:00:00Z", "2026-03-01T01:00:00Z", 10, 35)
    conn.close()

    response = client.get(f"/api/tbr/{entry.id}/sessions")

    assert response.status_code == 200
    by_source = {row["source"]: row for row in response.json()}
    assert by_source["ebook"]["pages"] == 20
    assert by_source["audiobook"]["pages"] is None  # no page concept for audio
    assert by_source["physical"]["pages"] == 25  # exact: 35 - 10


def test_api_session_log_requires_ownership(client):
    owner = _make_user("Owner")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, owner.id, book.id)
    conn.close()

    _logged_in_client(client)
    response = client.get(f"/api/tbr/{entry.id}/sessions")

    assert response.status_code == 404


def test_api_remove_session_log_entry_soft_deletes_ebook_session(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="finished")
    models.add_cached_reading_sessions(conn, entry.id, "EBOOK", [{"id": 1, "startTime": "2026-01-01T00:00:00Z"}])
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/sessions/ebook/1/remove")

    assert response.status_code == 204
    conn = models.get_connection()
    assert models.list_cached_reading_sessions(conn, entry.id, "EBOOK") == []
    conn.close()


def test_api_remove_session_log_entry_never_resurrected_by_a_later_resync(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="finished")
    models.add_cached_reading_sessions(conn, entry.id, "EBOOK", [{"id": 1, "startTime": "2026-01-01T00:00:00Z"}])
    conn.close()

    client.post(f"/api/tbr/{entry.id}/sessions/ebook/1/remove")

    conn = models.get_connection()
    # Same session id reappearing from a later Grimmory fetch must stay excluded.
    models.add_cached_reading_sessions(conn, entry.id, "EBOOK", [{"id": 1, "startTime": "2026-01-01T00:00:00Z"}])
    assert models.list_cached_reading_sessions(conn, entry.id, "EBOOK") == []
    conn.close()


def test_api_remove_session_log_entry_removes_physical_session(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    session = models.add_physical_reading_session(
        conn, entry.id, "2026-08-21T10:00:00Z", "2026-08-21T11:00:00Z", 0, 140
    )
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/sessions/physical/{session.id}/remove")

    assert response.status_code == 204
    conn = models.get_connection()
    assert models.get_physical_reading_session(conn, session.id) is None
    conn.close()


def test_api_remove_session_log_entry_rejects_unknown_source(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    conn.close()

    response = client.post(f"/api/tbr/{entry.id}/sessions/paperback/1/remove")

    assert response.status_code == 422


def test_api_group_duplicate_sessions_requires_ownership(client):
    owner = _make_user("Owner")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, owner.id, book.id, status="finished")
    conn.close()

    _logged_in_client(client)
    response = client.post(f"/api/tbr/{entry.id}/sessions/group")

    assert response.status_code == 404


def test_api_remove_session_log_entry_requires_ownership(client):
    owner = _make_user("Owner")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, owner.id, book.id, status="finished")
    models.add_cached_reading_sessions(conn, entry.id, "EBOOK", [{"id": 1, "startTime": "2026-01-01T00:00:00Z"}])
    conn.close()

    _logged_in_client(client)
    response = client.post(f"/api/tbr/{entry.id}/sessions/ebook/1/remove")

    assert response.status_code == 404
    conn = models.get_connection()
    assert len(models.list_cached_reading_sessions(conn, entry.id, "EBOOK")) == 1  # untouched
    conn.close()


def test_api_book_detail_includes_physical_sessions_merged_into_reading_bucket(client):
    # DESIGN-multi-edition-refactor.md Decisions 7-9: a manually-logged physical session is
    # converted to a Grimmory-shaped dict and merges into the Reading tile bucket (not a third
    # tab), contributes to the unified progress figure, and derives started_at like any other
    # linked edition's earliest session.
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_tbr_entry_owns_physical(conn, entry.id, True)
    models.set_tbr_entry_physical_page_count(conn, entry.id, 400)
    models.add_physical_reading_session(
        conn, entry.id, "2026-08-21T10:00:00Z", "2026-08-21T11:00:00Z", 0, 140
    )
    conn.close()

    _sync_sessions(user.id)
    response = client.get(f"/api/book/{entry.id}")

    assert response.status_code == 200
    body = response.json()
    assert body["entry"]["started_at"] == "2026-08-21"
    assert body["progress_percent"] == 35.0
    assert any(t["label"] == "Reading Days" for t in body["tiles"])
    assert body["audiobook_tiles"] == []
    assert body["editions"] == [{"source": "physical", "pages": 140, "seconds": 3600}]
    assert body["physical_page"] == 140  # find your spot: page of the reader's own copy


def test_api_book_detail_ignores_physical_sessions_when_not_owned(client):
    # A physical session logged before owns_physical was turned off (or never turned on) must
    # not affect stats/started_at the UI hides it from - see api_book_detail's owns_physical gate.
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_tbr_entry_physical_page_count(conn, entry.id, 400)
    models.add_physical_reading_session(
        conn, entry.id, "2026-08-21T10:00:00Z", "2026-08-21T11:00:00Z", 0, 140
    )
    conn.close()

    response = client.get(f"/api/book/{entry.id}")

    assert response.status_code == 200
    body = response.json()
    assert body["entry"]["started_at"] is None
    assert body["progress_percent"] is None


def test_api_reorder_wanted_shelf(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    a = models.add_tbr_entry(conn, user.id, models.create_book(conn, title="A").id)
    b = models.add_tbr_entry(conn, user.id, models.create_book(conn, title="B").id)
    c = models.add_tbr_entry(conn, user.id, models.create_book(conn, title="C").id)
    conn.close()

    response = client.post("/api/shelf/wanted/reorder", json={"entry_ids": [b.id, c.id, a.id]})

    assert response.status_code == 200
    body = response.json()
    assert [e["book"]["title"] for e in body["entries"]] == ["B", "C", "A"]

    # Persisted, not just reflected in the immediate response.
    refreshed = client.get("/api/shelf/wanted")
    assert [e["book"]["title"] for e in refreshed.json()["entries"]] == ["B", "C", "A"]

    # Home page's wanted shelf reflects the same order.
    home = client.get("/api/home")
    home_wanted = next(s for s in home.json()["shelves"] if s["status"] == "wanted")
    assert [e["book"]["title"] for e in home_wanted["entries"]] == ["B", "C", "A"]


def test_api_reorder_wanted_shelf_cannot_touch_another_users_entry(client):
    owner = _make_user("Owner")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    owners_entry = models.add_tbr_entry(conn, owner.id, book.id)
    conn.close()

    _logged_in_client(client)  # a different user ("Alice")
    response = client.post("/api/shelf/wanted/reorder", json={"entry_ids": [owners_entry.id]})

    assert response.status_code == 200  # silently no-ops the id it doesn't own, not an error
    conn = models.get_connection()
    untouched = models.get_tbr_entry(conn, owners_entry.id)
    conn.close()
    assert untouched.sort_order == owners_entry.sort_order


def test_api_reorder_wanted_shelf_ignores_non_wanted_entry_ids(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    reading_entry = models.add_tbr_entry(
        conn, user.id, models.create_book(conn, title="Reading Book").id, status="reading"
    )
    conn.close()

    response = client.post("/api/shelf/wanted/reorder", json={"entry_ids": [reading_entry.id]})

    assert response.status_code == 200
    conn = models.get_connection()
    untouched = models.get_tbr_entry(conn, reading_entry.id)
    conn.close()
    assert untouched.sort_order is None


# --- book detail ---


def test_api_book_detail_not_found_returns_404(client):
    _logged_in_client(client)
    response = client.get("/api/book/999")
    assert response.status_code == 404


def test_api_book_detail_includes_tiles_and_daily_pages(client, monkeypatch):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.set_book_grimmory_id(conn, book.id, 42)
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_tbr_entry_started_at(conn, entry.id, "2026-01-01", manual=True)
    models.set_grimmory_refresh_token(conn, user.id, "stored-refresh")
    conn.close()

    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: "access-token")
    monkeypatch.setattr(
        library_check,
        "fetch_reading_sessions_for_book",
        lambda base_url, token, book_id: [
            {
                "id": 906,
                "startTime": "2026-01-01T10:00:00Z",
                "endProgress": 10.0,
                "progressDelta": 10.0,
                "durationSeconds": 600,
            }
        ],
    )

    _sync_sessions(user.id)
    response = client.get(f"/api/book/{entry.id}")

    assert response.status_code == 200
    body = response.json()
    assert body["progress_percent"] == 10.0
    # No page count: the session's day still counts, with no page-equivalents.
    assert [(d["date"], d["pages"]) for d in body["days"]] == [("2026-01-01", 0.0)]
    assert any(t["label"] == "Reading Days" for t in body["tiles"])


def test_api_book_detail_does_not_fall_back_to_audiobook_progress_percent_when_unpaired(client, monkeypatch):
    # entry.audiobook_progress_percent only applies to a *paired* audiobook (Pass 2b) - without a
    # pairing, progress_percent must stay None and tiles must never show "Listening" labels just
    # because the book's own format happens to be AUDIOBOOK.
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="A Memory Called Empire")
    models.set_book_grimmory_id(conn, book.id, 42)
    models.set_book_format(conn, book.id, "AUDIOBOOK")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_tbr_entry_started_at(conn, entry.id, "2026-01-01", manual=True)
    models.set_tbr_entry_audiobook_progress_percent(conn, entry.id, 63.2)
    models.set_grimmory_refresh_token(conn, user.id, "stored-refresh")
    conn.close()

    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: "access-token")
    monkeypatch.setattr(
        library_check,
        "fetch_reading_sessions_for_book",
        lambda base_url, token, book_id: [
            {
                "id": 921,
                "bookType": "AUDIOBOOK",
                "startTime": "2026-01-01T10:00:00Z",
                "endProgress": None,
                "progressDelta": None,
                "durationSeconds": 1800,
            }
        ],
    )

    _sync_sessions(user.id)
    response = client.get(f"/api/book/{entry.id}")

    assert response.status_code == 200
    body = response.json()
    assert body["progress_percent"] is None
    assert not any(t["label"] == "Listening Days" for t in body["tiles"])
    assert any(t["label"] == "Reading Days" for t in body["tiles"])
    assert body["entry"]["has_paired_audiobook"] is False
    assert body["audiobook_tiles"] == []


def test_api_book_detail_includes_paired_audiobook_stats(client, monkeypatch):
    user = _logged_in_client(client)
    conn = models.get_connection()
    ebook = models.create_book(conn, title="A Memory Called Empire")
    models.set_book_grimmory_id(conn, ebook.id, 42)
    entry = models.add_tbr_entry(conn, user.id, ebook.id, status="reading")
    models.set_tbr_entry_started_at(conn, entry.id, "2026-01-01", manual=True)
    models.set_tbr_entry_audiobook_progress_percent(conn, entry.id, 63.2)
    pair_audiobook(conn, 99, 42)
    # api_book_detail now reads linked_editions (DESIGN-multi-edition-refactor.md Phase 2 fix),
    # not audiobook_pairings directly - populate both, matching what the real dual-write endpoint
    # (api_admin_pair_audiobook) would actually produce.
    models.set_grimmory_refresh_token(conn, user.id, "stored-refresh")
    conn.close()

    def fake_sessions(base_url, token, book_id):
        if book_id == 42:
            return [
                {
                    "id": 907,
                    "startTime": "2026-01-01T10:00:00Z",
                    "endProgress": 10.0,
                    "progressDelta": 10.0,
                    "durationSeconds": 600,
                }
            ]
        assert book_id == 99
        return [
            {
                "id": 922,
                "bookType": "AUDIOBOOK",
                "startTime": "2026-01-02T10:00:00Z",
                "endProgress": None,
                "progressDelta": None,
                "durationSeconds": 1800,
            }
        ]

    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: "access-token")
    monkeypatch.setattr(library_check, "fetch_reading_sessions_for_book", fake_sessions)

    _sync_sessions(user.id)
    response = client.get(f"/api/book/{entry.id}")

    assert response.status_code == 200
    body = response.json()
    assert body["entry"]["has_paired_audiobook"] is True
    # Unified progress (DESIGN-multi-edition-refactor.md Decision 5): the audiobook has no
    # session-level progress (Grimmory never populates it) so it falls back to its synced 63.2%
    # — further along than the ebook's own session-derived 10%, so the unified figure is the
    # audiobook's, not the ebook's. A high-water mark across editions, not "the ebook always wins".
    assert body["progress_percent"] == 63.2
    assert any(t["label"] == "Reading Days" for t in body["tiles"])
    # Time-spent-by-medium tiles stay split (Decision 6).
    assert any(t["label"] == "Listening Days" for t in body["audiobook_tiles"])
    assert any(t["label"] == "Time Spent Listening" for t in body["audiobook_tiles"])


def test_api_book_detail_days_merge_sessions_across_linked_editions(client, monkeypatch):
    # DESIGN-multi-edition-refactor.md Decision 5: one progress-over-time line built from every
    # linked edition's sessions, not two separate charts. Grimmory never actually populates
    # endProgress for real audiobook sessions (so this can't happen with today's Grimmory data),
    # but the merge itself must work generically rather than being hardcoded ebook-only.
    user = _logged_in_client(client)
    conn = models.get_connection()
    ebook = models.create_book(conn, title="A Memory Called Empire")
    models.set_book_grimmory_id(conn, ebook.id, 42)
    models.set_book_page_count(conn, ebook.id, 400)
    entry = models.add_tbr_entry(conn, user.id, ebook.id, status="reading")
    models.set_tbr_entry_started_at(conn, entry.id, "2026-01-01", manual=True)
    pair_audiobook(conn, 99, 42)
    # api_book_detail now reads linked_editions (DESIGN-multi-edition-refactor.md Phase 2 fix),
    # not audiobook_pairings directly - populate both, matching what the real dual-write endpoint
    # (api_admin_pair_audiobook) would actually produce.
    models.set_grimmory_refresh_token(conn, user.id, "stored-refresh")
    conn.close()

    def fake_sessions(base_url, token, book_id):
        if book_id == 42:
            return [{"id": 902, "startTime": "2026-01-01T10:00:00Z", "endProgress": 10.0, "progressDelta": 10.0, "durationSeconds": 600}]
        assert book_id == 99
        return [{"id": 903, "startTime": "2026-01-02T10:00:00Z", "endProgress": 25.0, "progressDelta": 25.0, "durationSeconds": 600}]

    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: "access-token")
    monkeypatch.setattr(library_check, "fetch_reading_sessions_for_book", fake_sessions)

    _sync_sessions(user.id)
    response = client.get(f"/api/book/{entry.id}")

    assert response.status_code == 200
    body = response.json()
    # Audiobook positions come from progress snapshots (none here), so listening adds time only.
    assert [(d["date"], d["ebook"], d["audiobook"]) for d in body["days"]] == [
        ("2026-01-01", 40.0, 0),
        ("2026-01-02", 0, 0),
    ]
    assert [(e["source"], e["pages"], e["seconds"]) for e in body["editions"]] == [
        ("ebook", 40, 600),
        ("audiobook", 0, 600),
    ]
    assert body["progress_percent"] == 25.0


def test_api_book_detail_derives_started_at_from_earliest_of_any_linked_edition(client, monkeypatch):
    # Regression test: a book started via a paired audiobook before the ebook was ever opened must
    # derive started_at from the audiobook's earlier session, not just the ebook's own (see
    # DESIGN-multi-edition-refactor.md, Decision 2 - previously only `sessions` was consulted here).
    user = _logged_in_client(client)
    conn = models.get_connection()
    ebook = models.create_book(conn, title="Dungeon Crawler Carl")
    models.set_book_grimmory_id(conn, ebook.id, 42)
    entry = models.add_tbr_entry(conn, user.id, ebook.id, status="reading")
    pair_audiobook(conn, 99, 42)
    # api_book_detail now reads linked_editions (DESIGN-multi-edition-refactor.md Phase 2 fix),
    # not audiobook_pairings directly - populate both, matching what the real dual-write endpoint
    # (api_admin_pair_audiobook) would actually produce.
    models.set_grimmory_refresh_token(conn, user.id, "stored-refresh")
    conn.close()

    def fake_sessions(base_url, token, book_id):
        if book_id == 42:  # ebook: opened later
            return [
                {
                    "id": 908,
                    "startTime": "2026-08-24T10:00:00Z",
                    "endProgress": 40.0,
                    "progressDelta": 40.0,
                    "durationSeconds": 3600,
                }
            ]
        assert book_id == 99  # audiobook: started first
        return [
            {
                "id": 923,
                "bookType": "AUDIOBOOK",
                "startTime": "2026-08-21T08:00:00Z",
                "endProgress": None,
                "progressDelta": None,
                "durationSeconds": 1800,
            }
        ]

    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: "access-token")
    monkeypatch.setattr(library_check, "fetch_reading_sessions_for_book", fake_sessions)

    _sync_sessions(user.id)
    response = client.get(f"/api/book/{entry.id}")

    assert response.status_code == 200
    assert response.json()["entry"]["started_at"] == "2026-08-21"

    conn = models.get_connection()
    assert models.get_tbr_entry(conn, entry.id).started_at == "2026-08-21"
    conn.close()


def test_api_book_detail_pages_per_day_uses_client_today_not_server_utc(client, monkeypatch):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.set_book_page_count(conn, book.id, 300)
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_tbr_entry_started_at(conn, entry.id, "2026-01-01", manual=True)
    conn.close()

    # No grimmory_book_id set, so the sessions fetch is skipped entirely — this exercises the
    # no-sessions Pages-per-day fallback path in app/stat_tiles.py.
    monkeypatch.setattr(dates, "today_local", lambda zone=None: date(2020, 1, 1))

    response = client.get(f"/api/book/{entry.id}", params={"today": "2026-01-10"})

    assert response.status_code == 200
    body = response.json()
    # 10 elapsed days (Jan 1 - Jan 10 inclusive) -> 300 / 10 = 30 pages/day, computed from the
    # client-supplied today, not the mocked-UTC 2020 date.
    assert any(t["label"] == "Pages per day" and t["value"] == "30" for t in body["tiles"])


def test_api_book_detail_keeps_cached_access_token_on_transient_fetch_failure(client, fake_grimmory):
    # A transient failure (5xx, timeout, connection error) doesn't mean the token itself is bad -
    # evicting it here would just force an unnecessary refresh-token rotation on the next request.
    # See GrimmoryError.is_auth_rejection.
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.set_book_grimmory_id(conn, book.id, 42)
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_grimmory_refresh_token(conn, user.id, "stored-refresh")
    conn.close()

    grimmory_auth.cache_access_token(user.id, "still-good-token", 7200)
    fake_grimmory.route("GET", "/api/v1/reading-sessions/book/42", status=503, json={})

    response = client.get(f"/api/book/{entry.id}")

    assert response.status_code == 200
    cached = grimmory_auth._access_token_cache.get(user.id)
    assert cached is not None and cached[0] == "still-good-token"


# --- stats / calendar ---


def test_api_stats_counts_books_finished_this_year(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    year = date.today().year
    models.set_tbr_entry_status(conn, entry.id, "finished", f"{year}-06-01T00:00:00+00:00")
    conn.close()

    response = client.get("/api/stats")

    assert response.status_code == 200
    body = response.json()
    assert body["year"] == year
    assert body["finished_count"] == 1
    assert any(
        t["label"] == "Books finished" and t["value"] == "1" for t in body["tile_groups"]["overview"]
    )


def test_api_stats_year_uses_client_today_not_server_utc(client, monkeypatch):
    # Regression test: on Jan 1, the server's UTC clock can still read Dec 31 of the previous year
    # for a viewer east of UTC (see app/deps.py:resolve_client_today) - /api/stats must use the
    # client-supplied year, not fall back to a stale UTC year.
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    models.set_tbr_entry_status(conn, entry.id, "finished", "2027-01-01T00:30:00+00:00")
    conn.close()
    monkeypatch.setattr(dates, "today_local", lambda zone=None: date(2026, 12, 31))

    response = client.get("/api/stats", params={"today": "2027-01-01"})

    assert response.status_code == 200
    body = response.json()
    assert body["year"] == 2027
    assert body["finished_count"] == 1


def test_api_pages_only_read_storage(client, monkeypatch):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.set_book_grimmory_id(conn, book.id, 42)
    entry = models.add_tbr_entry(conn, user.id, book.id)
    year = date.today().year
    models.set_tbr_entry_status(conn, entry.id, "finished", f"{year}-06-02T00:00:00+00:00")
    models.set_tbr_entry_started_at(conn, entry.id, f"{year}-05-01", manual=True)
    models.add_cached_reading_sessions(conn, entry.id, "EBOOK", [
        {"id": 904, "startTime": f"{year}-06-01T10:00:00Z", "endProgress": 10.0, "progressDelta": 10.0, "durationSeconds": 600}
    ])
    models.set_grimmory_refresh_token(conn, user.id, "stored-refresh")
    before = [tuple(r) for r in conn.execute("SELECT * FROM tbr_entries")]
    conn.close()

    def no_grimmory(*a, **k):
        raise AssertionError("a page called Grimmory")

    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", no_grimmory)
    monkeypatch.setattr(library_check, "fetch_reading_sessions_for_book", no_grimmory)

    detail = client.get(f"/api/book/{entry.id}")
    stats = client.get("/api/stats")
    calendar = client.get("/api/calendar", params={"month": f"{year}-06"})

    assert detail.status_code == stats.status_code == calendar.status_code == 200
    assert any(t["label"] == "Reading Days" for t in detail.json()["tiles"])
    conn = models.get_connection()
    assert [tuple(r) for r in conn.execute("SELECT * FROM tbr_entries")] == before
    conn.close()


def test_api_adding_a_physical_session_rederives_started_at(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_tbr_entry_started_at(conn, entry.id, "2026-03-01T00:00:00+00:00")
    models.set_tbr_entry_owns_physical(conn, entry.id, True)
    conn.close()

    response = client.post(
        f"/api/tbr/{entry.id}/physical-sessions",
        json={"start_time": "2026-02-10T20:00:00Z", "end_time": "2026-02-10T21:00:00Z", "start_page": 0, "end_page": 30},
    )

    assert response.status_code in (200, 201)
    conn = models.get_connection()
    assert models.get_tbr_entry(conn, entry.id).started_at.startswith("2026-02-10")
    conn.close()


def test_api_calendar_places_reading_span_on_grid(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_tbr_entry_started_at(conn, entry.id, "2026-08-05", manual=True)
    conn.close()

    response = client.get("/api/calendar", params={"month": "2026-08"})

    assert response.status_code == 200
    body = response.json()
    assert body["year"] == 2026
    assert body["month"] == 8
    assert [s["entry_id"] for s in body["spans"]] == [entry.id]

    cell = next(c for week in body["grid"] for c in week if c["date"] == "2026-08-05")
    assert cell["active_entry_ids"] == [entry.id]
    assert cell["cover_entry_ids"] == [entry.id]


def test_api_calendar_month_defaults_to_client_today_not_server_utc(client, monkeypatch):
    # Regression test: the server's UTC clock can lag hours behind a viewer east of UTC - without
    # a client-supplied "today", a request right after local midnight could fall back to the
    # *previous* month's calendar. Mock the server's UTC "now" into a different month than the
    # client's local today to catch that.
    _logged_in_client(client)
    monkeypatch.setattr(dates, "today_local", lambda zone=None: date(2026, 7, 31))

    response = client.get("/api/calendar", params={"today": "2026-08-01"})

    assert response.status_code == 200
    body = response.json()
    assert (body["year"], body["month"]) == (2026, 8)


def test_api_calendar_is_today_follows_client_supplied_today(client, monkeypatch):
    _logged_in_client(client)
    monkeypatch.setattr(dates, "today_local", lambda zone=None: date(2026, 8, 20))

    response = client.get(
        "/api/calendar", params={"month": "2026-08", "today": "2026-08-21"}
    )

    assert response.status_code == 200
    body = response.json()
    cells = {c["date"]: c for week in body["grid"] for c in week}
    assert cells["2026-08-21"]["is_today"] is True
    assert cells["2026-08-21"]["is_future"] is False
    assert cells["2026-08-20"]["is_today"] is False
    assert cells["2026-08-22"]["is_future"] is True


# --- settings ---


def test_api_settings_returns_goal_and_spice_labels(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    models.upsert_goal(conn, user.id, 2026, 12)
    conn.close()

    response = client.get("/api/settings", params={"today": "2026-12-07"})

    assert response.status_code == 200
    body = response.json()
    assert body["goal"]["target_count"] == 12
    assert body["grimmory_admin_configured"] is False
    assert len(body["spice_labels"]) == 6


def test_api_settings_goal_year_uses_client_today_not_server_utc(client, monkeypatch):
    _logged_in_client(client)
    monkeypatch.setattr(dates, "today_local", lambda zone=None: date(2026, 12, 31))

    response = client.get("/api/settings", params={"today": "2027-01-01"})

    assert response.status_code == 200
    assert response.json()["goal_year"] == 2027


def test_api_settings_goal_upserts(client):
    _logged_in_client(client)
    response = client.post(
        "/api/settings/goal", params={"today": "2026-12-07"}, json={"target_count": 30, "year": 2026}
    )
    assert response.status_code == 200
    assert response.json() == {"id": response.json()["id"], "year": 2026, "target_count": 30}


def test_api_settings_goal_keeps_each_year_separate(client):
    user = _logged_in_client(client)
    client.post("/api/settings/goal", params={"today": "2026-12-07"}, json={"target_count": 30, "year": 2026})
    client.post("/api/settings/goal", params={"today": "2027-01-02"}, json={"target_count": 40, "year": 2027})

    conn = models.get_connection()
    assert models.get_goal(conn, user.id, 2026).target_count == 30
    assert models.get_goal(conn, user.id, 2027).target_count == 40
    conn.close()


def test_api_settings_goal_can_be_set_for_next_year(client):
    _logged_in_client(client)
    response = client.post(
        "/api/settings/goal", params={"today": "2026-12-07"}, json={"target_count": 25, "year": 2027}
    )
    assert response.status_code == 200


def test_api_settings_goal_rejects_past_year(client):
    _logged_in_client(client)
    response = client.post(
        "/api/settings/goal", params={"today": "2027-01-02"}, json={"target_count": 30, "year": 2026}
    )
    assert response.status_code == 400


def test_api_settings_goal_rejects_non_positive_target(client):
    _logged_in_client(client)
    response = client.post(
        "/api/settings/goal", params={"today": "2026-12-07"}, json={"target_count": 0, "year": 2026}
    )
    assert response.status_code == 422


def test_api_stats_shows_the_requested_years_goal_and_lists_years(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    models.upsert_goal(conn, user.id, 2026, 30)
    models.upsert_goal(conn, user.id, 2027, 40)
    book = models.create_book(conn, "Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="finished")
    conn.execute("UPDATE tbr_entries SET finished_at = '2025-06-01' WHERE id = ?", (entry.id,))
    conn.commit()
    conn.close()

    current = client.get("/api/stats", params={"today": "2027-01-02"}).json()
    past = client.get("/api/stats", params={"today": "2027-01-02", "year": 2026}).json()
    older = client.get("/api/stats", params={"today": "2027-01-02", "year": 2025}).json()

    assert current["year"] == 2027 and current["goal"]["target_count"] == 40
    assert past["year"] == 2026 and past["goal"]["target_count"] == 30
    assert older["goal"] is None and older["finished_count"] == 1
    assert current["years"] == [2027, 2026, 2025]


def test_api_settings_sync_uses_stored_session_when_password_blank(client, monkeypatch):
    user = _logged_in_client(client)
    conn = models.get_connection()
    models.set_grimmory_refresh_token(conn, user.id, "stored-refresh")
    conn.close()

    monkeypatch.setattr(
        grimmory_auth, "get_valid_access_token", lambda conn, u: "refreshed-access-token"
    )
    sync_calls = []
    monkeypatch.setattr(
        library_check,
        "sync_user_reading_status",
        lambda conn, user_id, base_url, access_token: sync_calls.append(access_token),
    )

    response = client.post("/api/settings/sync", json={})

    assert response.status_code == 200
    assert response.json() == {"error": None}
    assert sync_calls == ["refreshed-access-token"]


def test_api_settings_sync_prompts_reconnect_when_no_valid_session(client, monkeypatch):
    _logged_in_client(client)
    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: None)

    response = client.post("/api/settings/sync", json={})

    assert response.status_code == 200
    assert response.json() == {"error": "reconnect_needed"}


def _configure_grimmory_admin(username="kyle-admin", password="adminpass"):
    conn = models.get_connection()
    models.set_service_account(conn, username=username, password=password)
    conn.close()


def test_api_settings_spice_sets_level_and_calls_sync(client, monkeypatch):
    user = _logged_in_client(client)
    _configure_grimmory_admin()
    monkeypatch.setattr(grimmory_auth, "_admin_login", lambda base_url, u, p: "admin-token")
    monkeypatch.setattr(grimmory_api, "find_grimmory_user_id", lambda base_url, token, username: 42)
    sync_calls = []
    monkeypatch.setattr(
        grimmory_api,
        "sync_restriction_level",
        lambda base_url, token, user_id, level: sync_calls.append((user_id, level)),
    )

    response = client.post("/api/settings/spice", json={"level": 3})

    assert response.status_code == 200
    assert response.json() == {"spice_level": 3, "error": None}
    assert sync_calls == [(42, 3)]


def test_api_settings_spice_clamps_out_of_range_level(client, monkeypatch):
    _logged_in_client(client)
    _configure_grimmory_admin()
    monkeypatch.setattr(grimmory_auth, "_admin_login", lambda base_url, u, p: "admin-token")
    monkeypatch.setattr(grimmory_api, "find_grimmory_user_id", lambda base_url, token, username: 42)
    sync_calls = []
    monkeypatch.setattr(
        grimmory_api, "sync_restriction_level", lambda base_url, token, user_id, level: sync_calls.append(level)
    )

    response = client.post("/api/settings/spice", json={"level": 99})

    assert response.status_code == 200
    assert sync_calls == [5]


def test_api_settings_shelf_fields_default_for_fresh_user(client):
    _logged_in_client(client)

    response = client.get("/api/settings")

    assert response.status_code == 200
    body = response.json()
    assert body["want_to_read_shelf_id"] is None
    assert body["sync_to_device_enabled"] is False
    assert body["sync_to_device_shelf_id"] is None


def test_api_settings_shelves_not_configured(client, monkeypatch):
    _logged_in_client(client)
    monkeypatch.delenv(grimmory_auth.GRIMMORY_BASE_URL_ENV, raising=False)

    response = client.get("/api/settings/shelves")

    assert response.status_code == 200
    body = response.json()
    assert body["shelves"] == []
    assert body["error"] == "Grimmory login is not configured"


def test_api_settings_shelves_prompts_reconnect_when_no_valid_session(client, monkeypatch):
    _logged_in_client(client)
    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: None)

    response = client.get("/api/settings/shelves")

    assert response.status_code == 200
    body = response.json()
    assert body["shelves"] == []
    assert body["error"] == "reconnect_needed"


def test_api_settings_shelves_returns_own_shelves(client, monkeypatch):
    _logged_in_client(client)
    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: "access-token")
    monkeypatch.setattr(grimmory_api, "get_own_grimmory_user_id", lambda base_url, token: 7)
    monkeypatch.setattr(
        grimmory_api,
        "list_own_shelves",
        lambda base_url, token, own_id: [
            {"id": 1, "name": "Want to Read", "userId": own_id},
            {"id": 2, "name": "Booknook: Sync to Device", "userId": own_id},
        ],
    )

    response = client.get("/api/settings/shelves")

    assert response.status_code == 200
    body = response.json()
    assert body["error"] is None
    assert body["shelves"] == [
        {"id": 1, "name": "Want to Read"},
        {"id": 2, "name": "Booknook: Sync to Device"},
    ]


def test_api_settings_shelves_surfaces_library_check_unavailable(client, monkeypatch):
    _logged_in_client(client)
    monkeypatch.setattr(grimmory_auth, "get_valid_access_token", lambda conn, u: "access-token")
    monkeypatch.setattr(grimmory_api, "get_own_grimmory_user_id", lambda base_url, token: 7)

    def raise_unavailable(*a, **k):
        raise GrimmoryError("shelf api down")

    monkeypatch.setattr(grimmory_api, "list_own_shelves", raise_unavailable)

    response = client.get("/api/settings/shelves")

    assert response.status_code == 200
    body = response.json()
    assert body["shelves"] == []
    assert body["error"] == "shelf api down"


def test_api_settings_shelves_update_persists_and_round_trips(client):
    _logged_in_client(client)

    response = client.post(
        "/api/settings/shelves",
        json={
            "want_to_read_shelf_id": 1,
            "sync_to_device_enabled": True,
            "sync_to_device_shelf_id": 2,
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "want_to_read_shelf_id": 1,
        "sync_to_device_enabled": True,
        "sync_to_device_shelf_id": 2,
    }

    settings = client.get("/api/settings").json()
    assert settings["want_to_read_shelf_id"] == 1
    assert settings["sync_to_device_enabled"] is True
    assert settings["sync_to_device_shelf_id"] == 2


# --- search ---


def test_api_search_library_finds_catalog_match(client):
    _logged_in_client(client)
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13="9780441172719", isbn10=None, authors=["Frank Herbert"]
            )
        ],
    )
    conn.close()

    response = client.get("/api/search/library", params={"q": "dune"})

    assert response.status_code == 200
    body = response.json()
    assert body["results"][0]["title"] == "Dune"


def test_api_search_library_never_returns_audiobooks(client):
    _logged_in_client(client)
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"], format="EPUB",
            ),
            models.LibraryCatalogEntry(
                title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                format="AUDIOBOOK",
            ),
        ],
    )
    conn.close()

    response = client.get("/api/search/library", params={"q": "dune"})

    assert [r["title"] for r in response.json()["results"]] == ["Dune"]


def test_api_search_uses_hardcover_when_configured(client, monkeypatch):
    _logged_in_client(client)
    conn = models.get_connection()
    models.set_hardcover_api_key(conn, "test-key")
    conn.close()
    monkeypatch.setattr(search_routes,
        "search_hardcover",
        lambda q, key: [SearchResult(title="Dune (Hardcover)", author="Frank Herbert", isbn="123", cover_url=None)],
    )

    response = client.get("/api/search", params={"q": "dune"})

    assert response.status_code == 200
    body = response.json()
    assert body["results"][0]["title"] == "Dune (Hardcover)"
    assert body["show_more"] is True


def test_api_search_shows_fallback_error_on_hardcover_failure(client, monkeypatch):
    _logged_in_client(client)
    conn = models.get_connection()
    models.set_hardcover_api_key(conn, "test-key")
    conn.close()

    def fail(q, key):
        raise hardcover.HardcoverSearchError("boom")

    monkeypatch.setattr(search_routes, "search_hardcover", fail)

    response = client.get("/api/search", params={"q": "dune"})

    assert response.status_code == 200
    body = response.json()
    assert body["error"] is True
    assert "Hardcover search failed" in body["error_message"]


def test_api_search_more_returns_open_library_results(client, monkeypatch):
    _logged_in_client(client)
    monkeypatch.setattr(search_routes,
        "search_books",
        lambda q: [SearchResult(title="Dune (Open Library)", author="Frank Herbert", isbn="123", cover_url=None)],
    )

    response = client.get("/api/search/more", params={"q": "dune"})

    assert response.status_code == 200
    assert response.json()["results"][0]["title"] == "Dune (Open Library)"


def test_api_search_handles_upstream_failure(client, monkeypatch):
    _logged_in_client(client)

    def raise_error(q):
        raise httpx.HTTPError("boom")

    monkeypatch.setattr(search_routes, "search_books", raise_error)

    response = client.get("/api/search", params={"q": "dune"})

    assert response.status_code == 200
    assert response.json()["error"] is True


# --- preferences ---


def test_api_set_view_preference_persists_choice(client):
    user = _logged_in_client(client)
    response = client.post("/api/preferences/view", json={"view": "cover"})
    assert response.status_code == 204
    conn = models.get_connection()
    stored = models.get_user(conn, user.id)
    conn.close()
    assert stored.view_preference == "cover"


def test_api_set_view_preference_rejects_invalid_value(client):
    _logged_in_client(client)
    response = client.post("/api/preferences/view", json={"view": "bogus"})
    assert response.status_code == 422


# --- admin (no in-app auth, matching the HTML routes' posture) ---


def test_api_admin_shows_aggregate_entries_from_every_user(client, as_admin):
    user = _make_user("Bob")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.add_tbr_entry(conn, user.id, book.id)
    conn.close()

    response = client.get("/api/admin")

    assert response.status_code == 200
    body = response.json()
    assert body["needed_entries"][0]["title"] == "Dune"
    assert body["needed_entries"][0]["wanted_by"] == ["Bob"]


def test_api_admin_needed_entry_exposes_book_id(client, as_admin):
    user = _make_user("Bob")
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.add_tbr_entry(conn, user.id, book.id)
    conn.close()

    response = client.get("/api/admin")

    assert response.json()["needed_entries"][0]["id"] == book.id


def _configure_library_check():
    conn = models.get_connection()
    models.set_service_account(conn, username="tbr-sync", password="hunter2")
    conn.close()


def test_api_admin_manual_match_moves_entry_to_owned_using_book_fields(client, as_admin):
    _configure_library_check()
    user = _make_user("Bob")
    conn = models.get_connection()
    # Deliberately mismatched fuzzy fields — the fuzzy matcher would never auto-match these.
    book = models.create_book(conn, title="My Local Title", author="Some Author")
    models.add_tbr_entry(conn, user.id, book.id)
    models.replace_library_catalog(
        conn,
        [models.LibraryCatalogEntry(
            title="Completely Different Catalog Title", isbn13=None, isbn10=None,
            authors=["Someone Else"], grimmory_id=42,
        )],
    )
    conn.close()

    response = client.post(f"/api/admin/books/{book.id}/match", json={"grimmory_id": 42})
    assert response.status_code == 204

    body = client.get("/api/admin").json()
    assert body["needed_entries"] == []
    owned = body["owned_entries"][0]
    assert owned["id"] == book.id
    assert owned["title"] == "My Local Title"  # the book's own title, not the catalog row's
    assert owned["author"] == "Some Author"
    assert owned["manually_matched"] is True
    assert owned["grimmory_id"] == 42


def test_api_admin_splits_audiobooks_into_their_own_list(client, as_admin):
    _configure_library_check()
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=1, format="EPUB",
            ),
            models.LibraryCatalogEntry(
                title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=2, format="AUDIOBOOK",
            ),
        ],
    )
    conn.close()

    body = client.get("/api/admin").json()

    assert [row["title"] for row in body["owned_entries"]] == ["Dune"]
    assert [row["title"] for row in body["audiobook_entries"]] == ["Dune (Audiobook)"]


def test_api_admin_pair_audiobook_sets_paired_ebook_title(client, as_admin):
    _configure_library_check()
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=1, format="EPUB",
            ),
            models.LibraryCatalogEntry(
                title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=2, format="AUDIOBOOK",
            ),
        ],
    )
    conn.close()

    response = client.post("/api/admin/audiobooks/2/pair", json={"ebook_grimmory_id": 1})
    assert response.status_code == 204

    body = client.get("/api/admin").json()
    assert body["audiobook_entries"][0]["paired_ebook_title"] == "Dune"


def test_api_admin_unpair_book_audiobook_drops_pair_and_listening_sessions(client, as_admin):
    user = _make_user("Bob")
    conn = models.get_connection()
    pair_audiobook(conn, 99, 1)
    book_id = models.find_book_id_for_grimmory_id(conn, 1)
    models.add_tbr_entry(conn, user.id, book_id)
    entry_id = models.list_tbr_entries_with_books(conn, user.id)[0].id
    models.add_cached_reading_sessions(
        conn, entry_id, "AUDIOBOOK", [{"id": 5, "startTime": "2026-01-01T10:00:00Z", "durationSeconds": 600}]
    )
    conn.close()

    response = client.post(f"/api/admin/books/{book_id}/unpair-audiobook")

    assert response.status_code == 204
    conn = models.get_connection()
    assert models.get_audiobook_pairings(conn) == {}
    assert models.find_book_id_for_grimmory_id(conn, 1) == book_id  # the ebook stays
    assert models.list_cached_reading_sessions(conn, entry_id, "AUDIOBOOK") == []
    conn.close()
    assert client.post(f"/api/admin/books/{book_id}/unpair-audiobook").status_code == 404


def test_api_admin_unpair_book_audiobook_keeps_audiobook_only_book(client, as_admin):
    conn = models.get_connection()
    book_id = models.create_book(conn, title="Dune").id
    models.pair_audiobook(conn, 99, book_id)  # no ebook edition: the audiobook is the book itself
    conn.close()

    assert client.post(f"/api/admin/books/{book_id}/unpair-audiobook").status_code == 404
    conn = models.get_connection()
    assert models.find_book_id_for_grimmory_id(conn, 99) == book_id
    conn.close()


def test_api_unpair_book_audiobook_is_admin_only(client):
    _logged_in_client(client)
    assert client.post("/api/admin/books/1/unpair-audiobook").status_code == 403


def test_api_admin_pair_audiobook_unpair_clears_it(client, as_admin):
    _configure_library_check()
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=1, format="EPUB",
            ),
            models.LibraryCatalogEntry(
                title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=2, format="AUDIOBOOK",
            ),
        ],
    )
    conn.close()
    assert client.post("/api/admin/audiobooks/2/pair", json={"ebook_grimmory_id": 1}).status_code == 204

    response = client.post("/api/admin/audiobooks/2/pair", json={"ebook_grimmory_id": None})
    assert response.status_code == 204

    body = client.get("/api/admin").json()
    assert body["audiobook_entries"][0]["paired_ebook_title"] is None


def test_api_admin_pair_audiobook_dual_writes_linked_editions(client, as_admin):
    # DESIGN-multi-edition-refactor.md Phase 1: linked_editions must be kept in sync with
    # audiobook_pairings for the whole transition window, not just backfilled once at migration
    # time - see the dual-write in api_admin_pair_audiobook.
    _configure_library_check()
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=1, format="EPUB",
            ),
            models.LibraryCatalogEntry(
                title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=2, format="AUDIOBOOK",
            ),
        ],
    )
    conn.close()

    assert client.post("/api/admin/audiobooks/2/pair", json={"ebook_grimmory_id": 1}).status_code == 204

    conn = models.get_connection()
    assert models.get_audiobook_pairings(conn) == {2: 1}
    assert models.get_linked_editions(conn) == [
        models.LinkedEdition(edition_grimmory_id=2, ebook_grimmory_id=1, format="AUDIOBOOK")
    ]
    conn.close()

    assert client.post("/api/admin/audiobooks/2/pair", json={"ebook_grimmory_id": None}).status_code == 204

    conn = models.get_connection()
    assert models.get_audiobook_pairings(conn) == {}
    assert models.get_linked_editions(conn) == []
    conn.close()


def test_api_admin_pair_audiobook_422s_and_leaves_no_partial_write_on_conflict(client, as_admin):
    # linked_editions' UNIQUE(ebook_grimmory_id, format) rejects a second audiobook paired to an
    # ebook that already has one - api_admin_pair_audiobook must surface that as a 422 and must
    # not have already written audiobook_pairings by the time it does (see the dual-write order).
    _configure_library_check()
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=1, format="EPUB",
            ),
            models.LibraryCatalogEntry(
                title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=2, format="AUDIOBOOK",
            ),
            models.LibraryCatalogEntry(
                title="Dune (Unabridged Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=3, format="AUDIOBOOK",
            ),
        ],
    )
    conn.close()

    assert client.post("/api/admin/audiobooks/2/pair", json={"ebook_grimmory_id": 1}).status_code == 204
    response = client.post("/api/admin/audiobooks/3/pair", json={"ebook_grimmory_id": 1})
    assert response.status_code == 422

    conn = models.get_connection()
    assert models.get_audiobook_pairings(conn) == {2: 1}
    assert models.get_linked_editions(conn) == [
        models.LinkedEdition(edition_grimmory_id=2, ebook_grimmory_id=1, format="AUDIOBOOK")
    ]
    conn.close()


def test_baseline_migration_backfills_linked_editions_from_audiobook_pairings(tmp_path):
    # A pre-versioning database with an audiobook_pairings row gets it copied into linked_editions.
    conn = models.get_connection(str(tmp_path / "backfill.db"))
    migrations._m001_baseline(conn)
    conn.execute("INSERT INTO audiobook_pairings VALUES (2, 1)")

    migrations._m001_baseline(conn)
    migrations._m001_baseline(conn)  # idempotency check

    assert [tuple(r) for r in conn.execute("SELECT * FROM linked_editions")] == [(2, 1, "AUDIOBOOK")]
    conn.close()


def test_baseline_migration_reconciles_legacy_duplicate_audiobook_pairings(tmp_path):
    # Two legacy audiobook_pairings rows sharing an ebook collide on the backfill; the losing row
    # must be cleaned out of audiobook_pairings too, not left dangling.
    conn = models.get_connection(str(tmp_path / "backfill_dup.db"))
    migrations._m001_baseline(conn)
    conn.executemany("INSERT INTO audiobook_pairings VALUES (?, 1)", [(2,), (3,)])

    migrations._m001_baseline(conn)

    linked = conn.execute("SELECT edition_grimmory_id, ebook_grimmory_id FROM linked_editions").fetchall()
    assert len(linked) == 1 and linked[0][1] == 1
    assert [tuple(r) for r in conn.execute("SELECT * FROM audiobook_pairings")] == [(linked[0][0], 1)]
    conn.close()


def test_api_admin_pair_audiobook_404s_for_non_audiobook_id(client, as_admin):
    _configure_library_check()
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [models.LibraryCatalogEntry(
            title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"], grimmory_id=1, format="EPUB",
        )],
    )
    conn.close()

    response = client.post("/api/admin/audiobooks/1/pair", json={"ebook_grimmory_id": None})

    assert response.status_code == 404


def test_api_admin_pair_audiobook_404s_for_unknown_ebook_id(client, as_admin):
    _configure_library_check()
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [models.LibraryCatalogEntry(
            title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
            grimmory_id=2, format="AUDIOBOOK",
        )],
    )
    conn.close()

    response = client.post("/api/admin/audiobooks/2/pair", json={"ebook_grimmory_id": 999})

    assert response.status_code == 404


def test_api_admin_pair_audiobook_422s_when_pairing_to_another_audiobook(client, as_admin):
    _configure_library_check()
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=2, format="AUDIOBOOK",
            ),
            models.LibraryCatalogEntry(
                title="Hobbit (Audiobook)", isbn13=None, isbn10=None, authors=["J.R.R. Tolkien"],
                grimmory_id=3, format="AUDIOBOOK",
            ),
        ],
    )
    conn.close()

    response = client.post("/api/admin/audiobooks/2/pair", json={"ebook_grimmory_id": 3})

    assert response.status_code == 422


def test_api_admin_library_search_excludes_audiobooks_when_requested(client, as_admin):
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"], format="EPUB",
            ),
            models.LibraryCatalogEntry(
                title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                format="AUDIOBOOK",
            ),
        ],
    )
    conn.close()

    response = client.get(
        "/api/admin/library-search", params={"q": "dune", "exclude_audiobooks": "true"}
    )

    assert [r["title"] for r in response.json()["results"]] == ["Dune"]


def test_api_admin_library_search_excludes_already_paired_ebooks_when_pairing(client, as_admin):
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=1, format="EPUB",
            ),
            models.LibraryCatalogEntry(
                title="Dune (Illustrated)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=2, format="EPUB",
            ),
            models.LibraryCatalogEntry(
                title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=3, format="AUDIOBOOK",
            ),
        ],
    )
    pair_audiobook(conn, 3, 1)
    conn.close()

    response = client.get(
        "/api/admin/library-search", params={"q": "dune", "exclude_audiobooks": "true"}
    )

    assert [r["title"] for r in response.json()["results"]] == ["Dune (Illustrated)"]


def test_api_admin_library_search_does_not_exclude_paired_ebooks_for_the_general_match_picker(client, as_admin):
    # Without exclude_audiobooks (the general needed->owned Match flow), an already-paired ebook
    # must still be selectable - the "don't suggest re-pairing" rule is specific to the audiobook
    # picker's mode.
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [
            models.LibraryCatalogEntry(
                title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"],
                grimmory_id=1, format="EPUB",
            ),
        ],
    )
    pair_audiobook(conn, 3, 1)
    conn.close()

    response = client.get("/api/admin/library-search", params={"q": "dune"})

    assert [r["title"] for r in response.json()["results"]] == ["Dune"]


def test_api_admin_match_rejects_duplicate_manual_match_target(client, as_admin):
    conn = models.get_connection()
    book_a = models.create_book(conn, title="Book A")
    book_b = models.create_book(conn, title="Book B")
    conn.close()

    first = client.post(f"/api/admin/books/{book_a.id}/match", json={"grimmory_id": 42})
    assert first.status_code == 204

    second = client.post(f"/api/admin/books/{book_b.id}/match", json={"grimmory_id": 42})

    assert second.status_code == 409
    assert "Book A" in second.json()["detail"]
    conn = models.get_connection()
    assert models.get_book(conn, book_b.id).manual_match_grimmory_id is None
    conn.close()


def test_api_admin_match_rejects_audiobook_target(client, as_admin):
    # Manually matching an ebook entry to an audiobook catalog row would make api_book_detail
    # surface the audiobook's Grimmory sessions as the book's own reading sessions - use the
    # dedicated audiobook pairing screen instead.
    _configure_library_check()
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.replace_library_catalog(
        conn,
        [models.LibraryCatalogEntry(
            title="Dune (Audiobook)", isbn13=None, isbn10=None, authors=["Frank Herbert"],
            grimmory_id=2, format="AUDIOBOOK",
        )],
    )
    conn.close()

    response = client.post(f"/api/admin/books/{book.id}/match", json={"grimmory_id": 2})

    assert response.status_code == 422
    conn = models.get_connection()
    assert models.get_book(conn, book.id).manual_match_grimmory_id is None
    conn.close()


def test_api_admin_match_rejects_duplicate_auto_match_target(client, as_admin):
    conn = models.get_connection()
    auto_matched = models.create_book(conn, title="Dune", author="Frank Herbert")
    models.set_book_grimmory_id(conn, auto_matched.id, 42)
    other_book = models.create_book(conn, title="Some Other Book")
    conn.close()

    response = client.post(f"/api/admin/books/{other_book.id}/match", json={"grimmory_id": 42})

    assert response.status_code == 409
    assert "Dune" in response.json()["detail"]
    conn = models.get_connection()
    assert models.get_book(conn, other_book.id).manual_match_grimmory_id is None
    conn.close()


def test_api_admin_unmatch_clears_pin_and_falls_back_to_auto_match(client, as_admin):
    _configure_library_check()
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune", author="Frank Herbert")
    models.replace_library_catalog(
        conn,
        [models.LibraryCatalogEntry(
            title="Dune", isbn13=None, isbn10=None, authors=["Frank Herbert"], grimmory_id=42,
        )],
    )
    conn.close()
    assert client.post(f"/api/admin/books/{book.id}/match", json={"grimmory_id": 42}).status_code == 204

    response = client.post(f"/api/admin/books/{book.id}/match", json={"grimmory_id": None})

    assert response.status_code == 204
    conn = models.get_connection()
    updated = models.get_book(conn, book.id)
    conn.close()
    assert updated.manual_match_grimmory_id is None
    assert updated.grimmory_book_id == 42  # still owned via the fuzzy auto-match


def test_api_admin_unmatch_clears_grimmory_id_when_no_auto_match_either(client, as_admin):
    _configure_library_check()
    conn = models.get_connection()
    book = models.create_book(conn, title="My Local Title", author="Some Author")
    models.replace_library_catalog(
        conn,
        [models.LibraryCatalogEntry(
            title="Completely Different Catalog Title", isbn13=None, isbn10=None,
            authors=["Someone Else"], grimmory_id=42,
        )],
    )
    conn.close()
    assert client.post(f"/api/admin/books/{book.id}/match", json={"grimmory_id": 42}).status_code == 204

    response = client.post(f"/api/admin/books/{book.id}/match", json={"grimmory_id": None})

    assert response.status_code == 204
    conn = models.get_connection()
    updated = models.get_book(conn, book.id)
    conn.close()
    assert updated.manual_match_grimmory_id is None
    assert updated.grimmory_book_id is None


def test_api_admin_match_unknown_book_404s(client, as_admin):
    response = client.post("/api/admin/books/999999/match", json={"grimmory_id": 42})
    assert response.status_code == 404


def test_api_admin_library_search_finds_catalog_books(client, as_admin):
    conn = models.get_connection()
    models.replace_library_catalog(
        conn,
        [models.LibraryCatalogEntry(
            title="Dune", isbn13="9780441172719", isbn10=None, authors=["Frank Herbert"],
        )],
    )
    conn.close()

    response = client.get("/api/admin/library-search", params={"q": "dune"})

    assert response.status_code == 200
    assert response.json()["results"][0]["title"] == "Dune"


def test_api_admin_settings_never_leaks_stored_passwords(client, as_admin):
    conn = models.get_connection()
    models.set_service_account(conn, username="tbr-sync", password="hunter2")
    models.set_hardcover_api_key(conn, "secret-key")
    conn.close()

    response = client.get("/api/admin/settings")

    assert response.status_code == 200
    body = response.json()
    assert body["service_account"] == {"username": "tbr-sync", "password_set": True}
    assert "hunter2" not in response.text
    assert body["hardcover_api_key_set"] is True
    assert "secret-key" not in response.text


def test_api_admin_settings_save_blank_password_keeps_existing_password(client, as_admin):
    conn = models.get_connection()
    models.set_service_account(conn, username="tbr-sync", password="hunter2")
    conn.close()

    response = client.post(
        "/api/admin/settings",
        json={"username": "tbr-sync", "sync_interval_minutes": 45},
    )

    assert response.status_code == 200
    conn = models.get_connection()
    account = models.get_service_account(conn)
    interval = models.get_sync_interval_minutes(conn)
    conn.close()
    assert account.password == "hunter2"
    assert interval == 45
    assert response.json()["sync_interval_minutes"] == 45


def test_api_login_runs_reading_status_sync_with_the_fresh_token(client, monkeypatch):
    monkeypatch.setattr(grimmory_auth, "login", lambda username, password: ("fresh-access", "fresh-refresh", 7200))
    synced = []
    monkeypatch.setattr(
        library_check, "sync_user_reading_status",
        lambda conn, user_id, base_url, token: synced.append(token),
    )

    response = client.post("/api/login", json={"username": "kyle", "password": "hunter2"})

    assert response.status_code == 200
    assert synced == ["fresh-access"]


def test_api_admin_settings_rejects_non_positive_sync_interval(client, as_admin):
    response = client.post("/api/admin/settings", json={"username": "svc", "sync_interval_minutes": 0})

    assert response.status_code == 422


def test_api_admin_requires_a_session(client):
    assert client.get("/api/admin").status_code == 401
    assert client.get("/api/admin/settings").status_code == 401


def test_api_admin_refuses_non_admin_users(client, monkeypatch):
    monkeypatch.setenv("TBR_ADMIN_USERNAME", "Admin")
    _logged_in_client(client)  # Alice

    assert client.get("/api/admin").status_code == 403
    assert client.post("/api/admin/settings", json={"username": "x"}).status_code == 403
    assert client.post("/api/admin/library-sync").status_code == 403


def test_api_admin_refuses_everyone_when_no_admin_is_configured(client, monkeypatch):
    monkeypatch.delenv("TBR_ADMIN_USERNAME", raising=False)
    _logged_in_client(client)

    assert client.get("/api/admin").status_code == 403


@pytest.mark.parametrize(
    "body,message",
    [
        ({"start_page": 10, "end_page": 10}, "End page must be after the start page"),
        ({"start_page": -1, "end_page": 5}, "Start page can't be negative"),
        ({"end_time": "2026-01-01T09:00:00Z"}, "End time must be after the start time"),
        ({"start_time": "not a time"}, "Start and end times must be valid times"),
    ],
)
def test_api_physical_session_validation_messages_are_readable(client, body, message):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    conn.close()
    payload = {"start_time": "2026-01-01T10:00:00Z", "end_time": "2026-01-01T11:00:00Z",
               "start_page": 0, "end_page": 20, **body}

    response = client.post(f"/api/tbr/{entry.id}/physical-sessions", json=payload)

    assert response.status_code == 422
    assert message in response.json()["detail"][0]["msg"]


def test_api_tbr_routes_404_for_someone_elses_entry(client):
    conn = models.get_connection()
    bob = models.get_or_create_user(conn, "Bob")
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, bob.id, book.id, status="reading")
    conn.close()
    _logged_in_client(client)  # Alice

    assert client.get(f"/api/tbr/{entry.id}/sessions").status_code == 404
    assert client.post(f"/api/tbr/{entry.id}/physical", json={"owns_physical": True}).status_code == 404
    assert client.get(f"/api/tbr/{entry.id}/physical-sessions").status_code == 404


def test_api_me_lists_the_library_capabilities(client):
    _logged_in_client(client)

    body = client.get("/api/me").json()

    assert set(body["capabilities"]) == {
        "sessions", "covers", "shelves", "device_shelf", "content_limits", "write_back"
    }


def test_api_me_lists_no_capabilities_without_a_library_server(client, monkeypatch):
    _logged_in_client(client)
    monkeypatch.delenv("GRIMMORY_BASE_URL")

    assert client.get("/api/me").json()["capabilities"] == []


def test_api_settings_pace_window_changes_the_pace_used(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    from app.domain.ledger import LedgerDay
    models.replace_daily_reading(conn, entry.id, [
        LedgerDay(date(2026, 12, 6), 300.0, 0),   # inside the last 30 days
        LedgerDay(date(2026, 8, 1), 1500.0, 0),   # this year, outside the last 90 days
    ])
    conn.close()
    today = {"today": "2026-12-07"}

    assert client.get("/api/settings", params=today).json()["pace"] == {
        "pages_per_day": round(300 / 90, 1), "window": "last_90", "label": "last 90 days",
    }
    response = client.post("/api/settings/pace", params=today, json={"window": "last_30"})
    assert response.json()["pages_per_day"] == 10.0
    assert client.get("/api/settings", params=today).json()["pace_window"] == "last_30"
    assert client.post("/api/settings/pace", json={"window": "weekly"}).status_code == 422


def test_api_book_detail_estimates_finish_from_the_readers_pace(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.set_book_page_count(conn, book.id, 300)
    models.set_book_grimmory_id(conn, book.id, 42)
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.add_cached_reading_sessions(conn, entry.id, "EBOOK", [
        {"id": 1, "startTime": "2026-12-01T10:00:00Z", "endProgress": 40.0, "progressDelta": 40.0, "durationSeconds": 600},
    ])
    library_check.recompute_entry(conn, entry.id)
    from app.domain.ledger import LedgerDay
    other = models.add_tbr_entry(conn, user.id, models.create_book(conn, title="Emma").id, status="finished")
    models.replace_daily_reading(conn, other.id, [LedgerDay(date(2026, 12, 1), 20 * 90 - 120, 0)])
    conn.close()

    tiles = client.get(f"/api/book/{entry.id}", params={"today": "2026-12-07"}).json()["tiles"]

    finish = next(t for t in tiles if t["label"] == "Estimated Completion")
    # 180 pages left at 20 pages/day (1800 pages in the last 90 days) = 9 days.
    assert finish["value"] == "Dec 16, 2026"


def _finished_book(conn, user, title, finished_at, pages=None):
    book = models.create_book(conn, title=title)
    entry = models.add_tbr_entry(conn, user.id, book.id)
    models.set_tbr_entry_status(conn, entry.id, "finished", finished_at)
    if pages:
        from app.domain.ledger import LedgerDay
        day = date.fromisoformat(finished_at[:10])
        models.replace_daily_reading(conn, entry.id, [LedgerDay(day, pages, 0)])
    return entry


def test_api_goals_breaks_the_year_down_by_month(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    models.upsert_goal(conn, user.id, 2026, 12)
    dune = _finished_book(conn, user, "Dune", "2026-02-10T12:00:00+00:00", pages=300)
    _finished_book(conn, user, "Emma", "2025-11-01T12:00:00+00:00")
    conn.close()

    body = client.get("/api/goals", params={"today": "2026-03-15"}).json()

    assert (body["year"], body["is_current"], body["finished_count"]) == (2026, True, 1)
    assert body["years"] == [2026, 2025]
    feb = body["months"][1]
    assert feb["books"] == [{"entry_id": dune.id, "title": "Dune", "cover_url": None}]
    assert (feb["pages"], feb["cumulative_books"], feb["target_cumulative"], feb["future"]) == (300, 1, 2, False)
    assert body["months"][3]["future"] is True
    assert body["review"] == []  # the year isn't over


def test_api_goals_reviews_a_past_year(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    _finished_book(conn, user, "Dune", "2025-04-10T12:00:00+00:00", pages=300)
    conn.close()

    body = client.get("/api/goals", params={"today": "2026-03-15", "year": 2025}).json()

    review = {t["label"]: (t["value"], t.get("sub")) for t in body["review"]}
    assert body["goal"] is None and body["is_current"] is False
    assert review["Books finished"] == ("1", None)
    assert review["Total pages read"] == ("300", None)
    assert review["Busiest month"] == ("Apr", "300 pages")


def test_api_goals_lists_a_year_without_reading_and_skips_its_review(client):
    _logged_in_client(client)

    body = client.get("/api/goals", params={"today": "2026-03-15", "year": 2020}).json()

    assert body["years"] == [2026, 2020]
    assert body["review"] == []


def test_api_book_detail_projects_the_finish_from_pace(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    models.set_book_page_count(conn, book.id, 400)
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.set_tbr_entry_reading_progress_percent(conn, entry.id, 50.0)
    _set_pace(conn, entry.id, 20, date(2026, 3, 1))
    conn.close()

    body = client.get(f"/api/book/{entry.id}", params={"today": "2026-03-01"}).json()

    assert (body["length"], body["estimated_page"]) == (400, 200)
    assert body["projected_finish"] == "2026-03-11"  # 200 pages left at 20 a day


def test_api_stats_time_periods_formats_and_goal_progress(client):
    user = _logged_in_client(client)
    from app.domain.ledger import LedgerDay

    conn = models.get_connection()
    book = models.create_book(conn, title="Dune")
    entry = models.add_tbr_entry(conn, user.id, book.id)
    models.set_tbr_entry_status(conn, entry.id, "finished", "2026-12-08T12:00:00+00:00")
    models.replace_daily_reading(conn, entry.id, [
        LedgerDay(date(2026, 12, 7), 40.0, 3600, by_source={"ebook": [30.0, 1800], "audiobook": [10.0, 1800]}),
        LedgerDay(date(2026, 12, 8), 20.0, 1200, by_source={"physical": [20.0, 1200]}),
    ])
    models.upsert_goal(conn, user.id, 2026, 10)
    conn.close()

    body = client.get("/api/stats", params={"today": "2026-12-09"}).json()

    week = next(p for p in body["periods"] if p["key"] == "week")
    tiles = {t["label"]: t for t in week["tiles"]}
    assert tiles["Pages read"]["value"] == "60"
    assert tiles["Days read"]["value"] == "2 of 3"
    assert tiles["Books finished"]["value"] == "1"
    assert tiles["Current streak"]["value"] == "2 days"
    year = {t["label"]: t for t in next(p for p in body["periods"] if p["key"] == "year")["tiles"]}
    assert year["Goal"]["value"] == "1 / 10" and year["Goal"]["sub"] == "8 behind"
    assert {f["key"]: round(f["value"]) for f in body["formats"]} == {"ebook": 30, "audiobook": 10, "physical": 20}
    assert body["months"][-1]["label"] == "Dec" and round(body["months"][-1]["pages"]) == 60
    assert [w["label"] for w in body["weekdays"]][0] == "Mon"


def test_api_wanted_shelf_gives_each_book_a_predicted_finish(client):
    user = _logged_in_client(client)
    conn = models.get_connection()
    done = models.add_tbr_entry(conn, user.id, models.create_book(conn, title="Done").id, status="finished")
    _set_pace(conn, done.id, 10, date(2026, 12, 20))
    for title in ("Short", "Long"):
        book = models.create_book(conn, title=title)
        models.set_book_page_count(conn, book.id, 50 if title == "Short" else 300)
        models.add_tbr_entry(conn, user.id, book.id)
    conn.close()

    entries = client.get("/api/shelf/wanted", params={"today": "2026-12-20"}).json()["entries"]

    assert [(e["book"]["title"], e["predicted_finish"]) for e in entries] == [
        ("Short", "2026-12-25"), ("Long", "2027-01-24")]


def test_api_admin_sorts_books_to_acquire_by_soonest_needed(client, as_admin):
    conn = models.get_connection()
    reader = models.get_or_create_user(conn, "Reader")
    done = models.add_tbr_entry(conn, reader.id, models.create_book(conn, title="Done").id, status="finished")
    _set_pace(conn, done.id, 10, date(2026, 12, 20))
    for title in ("Zebra", "Apple"):  # queue order: Zebra first
        book = models.create_book(conn, title=title)
        models.set_book_page_count(conn, book.id, 100)
        models.add_tbr_entry(conn, reader.id, book.id)
    models.add_tbr_entry(conn, as_admin.id, models.create_book(conn, title="Nobody's pace").id)
    conn.close()

    rows = client.get("/api/admin", params={"today": "2026-12-20"}).json()["needed_entries"]

    assert [(r["title"], r["needed_by"]) for r in rows] == [
        ("Zebra", "2026-12-20"), ("Apple", "2026-12-30"), ("Done", None), ("Nobody's pace", None)]
