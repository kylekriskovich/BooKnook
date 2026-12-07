import json
from datetime import date

import pytest

from app import migrations, models, sources
from app.sources.base import Account, Capability, LibrarySource
from app.sources.grimmory.client import GrimmoryError
from app.sources.grimmory.source import GrimmoryAuthProvider, GrimmorySource

BASE = "https://grimmory.example.com"


@pytest.fixture
def conn():
    connection = models.get_connection(":memory:")
    migrations.migrate(connection)
    yield connection
    connection.close()


def _bodies(fake_grimmory, method, path):
    return [json.loads(r.content) for r in fake_grimmory.requests if r.method == method and r.url.path == path]


def test_grimmory_source_meets_the_library_source_contract():
    source: LibrarySource = GrimmorySource(BASE)
    for name in ("catalog", "user_books", "sessions", "cover", "sync_shelf", "set_finished_date",
                 "mark_finished", "set_content_limit"):
        assert callable(getattr(source, name))
    assert source.capabilities == frozenset(Capability)


def test_get_source_is_none_without_grimmory_url(conn, monkeypatch):
    monkeypatch.delenv("GRIMMORY_BASE_URL", raising=False)

    assert sources.get_source(conn) is None


def test_get_source_builds_grimmory_with_configured_accounts(conn, monkeypatch):
    monkeypatch.setenv("GRIMMORY_BASE_URL", BASE + "/")
    models.set_library_settings(conn, username="sync", password="pw", sync_interval_minutes=60)

    source = sources.get_source(conn)

    assert source.base_url == BASE
    assert source.sync_account == Account("sync", "pw")
    assert source.admin_account is None


def test_unknown_library_source_is_refused(conn, monkeypatch):
    monkeypatch.setenv(sources.LIBRARY_SOURCE_ENV, "calibre")

    with pytest.raises(RuntimeError, match="not supported"):
        sources.get_source(conn)


def test_catalog_logs_in_with_the_sync_account(fake_grimmory):
    fake_grimmory.route("POST", "/api/v1/auth/login", json={"accessToken": "sync-token"})
    fake_grimmory.route("GET", "/api/v1/books", json=[{"id": 1, "title": "Dune"}])

    books = GrimmorySource(BASE, sync_account=Account("sync", "pw")).catalog()

    assert books == [{"id": 1, "title": "Dune"}]
    assert fake_grimmory.requests[1].headers["Authorization"] == "Bearer sync-token"


def test_catalog_without_sync_account_raises():
    with pytest.raises(GrimmoryError, match="not configured"):
        GrimmorySource(BASE).catalog()


def test_sync_shelf_sends_adds_and_removes_separately(fake_grimmory):
    fake_grimmory.route("POST", "/api/v1/books/shelves", json={})

    GrimmorySource(BASE).sync_shelf("token", 5, add=[1, 2], remove=[3])

    assert _bodies(fake_grimmory, "POST", "/api/v1/books/shelves") == [
        {"bookIds": [1, 2], "shelvesToAssign": [5], "shelvesToUnassign": []},
        {"bookIds": [3], "shelvesToAssign": [], "shelvesToUnassign": [5]},
    ]


def test_mark_finished_sets_primary_file_to_100_percent(fake_grimmory):
    fake_grimmory.route("GET", "/api/v1/books/42", json={"id": 42, "primaryFile": {"id": 99}})
    fake_grimmory.route("POST", "/api/v1/books/progress", json={})

    GrimmorySource(BASE).mark_finished("token", 42)

    assert _bodies(fake_grimmory, "POST", "/api/v1/books/progress") == [
        {"bookId": 42, "fileProgress": {"bookFileId": 99, "progressPercent": 100.0}}
    ]


def test_set_finished_date_posts_date(fake_grimmory):
    fake_grimmory.route("POST", "/api/v1/books/progress", json={})

    GrimmorySource(BASE).set_finished_date("token", 42, date(2026, 3, 1))

    assert _bodies(fake_grimmory, "POST", "/api/v1/books/progress") == [
        {"bookId": 42, "dateFinished": "2026-03-01T00:00:00Z"}
    ]


def test_set_content_limit_uses_admin_account(fake_grimmory):
    fake_grimmory.route("POST", "/api/v1/auth/login", json={"accessToken": "admin-token"})
    fake_grimmory.route("GET", "/api/v1/users", json=[{"id": 7, "username": "kyle"}])
    fake_grimmory.route("GET", "/api/v1/users/7/content-restrictions", json=[])
    fake_grimmory.route("PUT", "/api/v1/users/7/content-restrictions", json=[])

    GrimmorySource(BASE, admin_account=Account("admin", "pw")).set_content_limit("kyle", 3)

    [body] = _bodies(fake_grimmory, "PUT", "/api/v1/users/7/content-restrictions")
    assert body == [{"userId": 7, "restrictionType": "AGE_RATING", "mode": "EXCLUDE", "value": "18"}]


def test_auth_provider_login_stores_session_and_creates_user(conn, fake_grimmory, monkeypatch):
    monkeypatch.setenv("GRIMMORY_BASE_URL", BASE)
    fake_grimmory.route(
        "POST", "/api/v1/auth/login", json={"accessToken": "a", "refreshToken": "r", "expires": 7200}
    )
    provider = GrimmoryAuthProvider()

    user = provider.login(conn, "kyle", "pw")

    assert models.get_user(conn, user.id).grimmory_refresh_token == "r"
    assert provider.access_credential(conn, user) == "a"  # cached, no refresh call
