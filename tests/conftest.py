import pytest

from app import models
from app.sources.grimmory import auth as grimmory_auth


@pytest.fixture(autouse=True)
def _clear_grimmory_access_token_cache():
    """grimmory_auth._access_token_cache is a process-lifetime dict (see its docstring in
    app/sources/grimmory/auth.py); tests reuse small user ids across one shared process, so a leftover
    cached token could leak between tests. Cleared before and after every test."""
    grimmory_auth._access_token_cache.clear()
    yield
    grimmory_auth._access_token_cache.clear()


@pytest.fixture
def fake_grimmory(monkeypatch):
    """Fakes Grimmory at the httpx transport level. Register responses with
    fake_grimmory.route("GET", "/api/v1/books", json=[...]) (or handler=callable(request));
    unrouted requests get a 404. fake_grimmory.requests records every request sent."""
    import types

    import httpx

    routes: dict = {}
    sent: list = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        responder = routes.get((request.method, request.url.path))
        if responder is None:
            return httpx.Response(404, json={"message": "not routed in test"})
        return responder(request)

    def route(method, path, *, status=200, json=None, content=None, headers=None, handler=None):
        routes[(method, path)] = handler or (
            lambda request: httpx.Response(status, json=json, content=content, headers=headers)
        )

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs)
    )
    return types.SimpleNamespace(route=route, requests=sent)


def pair_audiobook(conn, audiobook_grimmory_id: int, ebook_grimmory_id: int, title: str = "Dune") -> None:
    """Admin pairing in tests: hangs the audiobook off the book holding the ebook, creating one."""
    book_id = models.find_book_id_for_grimmory_id(conn, ebook_grimmory_id)
    if book_id is None:
        book_id = models.create_book(conn, title=title).id
        models.set_book_grimmory_id(conn, book_id, ebook_grimmory_id)
    models.pair_audiobook(conn, audiobook_grimmory_id, book_id)
