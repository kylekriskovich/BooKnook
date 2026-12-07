import logging

import httpx
import pytest

from app.sources.grimmory.client import GrimmoryClient, GrimmoryError
from app.sources.grimmory.client import GrimmoryError

BASE = "https://grimmory.example.com/"


def test_get_json_sends_bearer_token_and_returns_body(fake_grimmory):
    fake_grimmory.route("GET", "/api/v1/books", json=[{"id": 1}])

    with GrimmoryClient(BASE, token="tok") as grimmory:
        books = grimmory.get_json("/api/v1/books", action="books", params={"page": 0})

    assert books == [{"id": 1}]
    [request] = fake_grimmory.requests
    assert request.headers["Authorization"] == "Bearer tok"
    assert str(request.url) == "https://grimmory.example.com/api/v1/books?page=0"


def test_request_without_token_sends_no_auth_header(fake_grimmory):
    fake_grimmory.route("POST", "/api/v1/auth/login", json={"accessToken": "a"})

    GrimmoryClient(BASE).post("/api/v1/auth/login", action="login", json={"username": "u"})

    assert "Authorization" not in fake_grimmory.requests[0].headers


def test_client_reuses_one_connection_inside_a_with_block(fake_grimmory, monkeypatch):
    fake_grimmory.route("GET", "/a", json={})
    opened = []
    patched = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: opened.append(1) or patched(**kw))

    with GrimmoryClient(BASE) as grimmory:
        grimmory.get_json("/a", action="a")
        grimmory.get_json("/a", action="a")

    assert len(opened) == 1


def test_error_status_becomes_grimmory_error_with_status(fake_grimmory, caplog):
    fake_grimmory.route("GET", "/api/v1/books", status=401, json={"message": "expired"})

    with caplog.at_level(logging.WARNING, logger="app.grimmory_api"), pytest.raises(GrimmoryError) as raised:
        GrimmoryClient(BASE, token="old").get_json("/api/v1/books", action="books")

    assert raised.value.status_code == 401
    assert raised.value.is_auth_rejection
    assert len(caplog.records) == 1  # logged once, by the response hook
    assert "expired" in caplog.records[0].getMessage()


def test_connection_failure_becomes_grimmory_error_without_status(monkeypatch, caplog):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(refuse), **kw))

    with caplog.at_level(logging.WARNING, logger="app.grimmory_api"), pytest.raises(GrimmoryError) as raised:
        GrimmoryClient(BASE).get_json("/api/v1/books", action="catalog fetch")

    assert raised.value.status_code is None
    assert not raised.value.is_auth_rejection
    assert "catalog fetch" in caplog.records[0].getMessage()
