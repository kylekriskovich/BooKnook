"""Book search: the library catalog, Open Library and Hardcover."""

import sqlite3

import httpx
from fastapi import APIRouter, Depends

from app import schemas
from app.deps import get_db, require_user
from app.hardcover import HardcoverSearchError, search_hardcover
from app.metadata import search_books, SearchResult
from app.models import get_hardcover_api_key, User
from app.routes.common import library_search_results

router = APIRouter()

def _open_library_results(query: str) -> "tuple[list[SearchResult], bool]":
    """Runs an Open Library search - (results, error), error=True on any network failure."""
    try:
        return search_books(query), False
    except httpx.HTTPError:
        return [], True


@router.get("/api/search/library", response_model=schemas.SearchOut)
def api_search_library(
    q: str = "",
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    # Audiobooks are never a valid search-to-add result for a regular user - only the paired ebook
    # (if any) is listable/searchable in BooKnook. See find_catalog_match's own audiobook guard for
    # the parallel rule on the owned-check side.
    return library_search_results(db_connection, q.strip(), exclude_audiobooks=True)


@router.get("/api/search", response_model=schemas.SearchOut)
def api_search(
    q: str = "",
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    query = q.strip()
    hardcover_key = get_hardcover_api_key(db_connection)

    error = False
    error_message = None
    results = []
    if query and hardcover_key:
        try:
            results = search_hardcover(query, hardcover_key)
        except HardcoverSearchError:
            error = True
            error_message = "Hardcover search failed — try Open Library below."
    elif query:
        results, error = _open_library_results(query)

    return schemas.SearchOut(
        query=query,
        results=[schemas.SearchResultOut(**vars(r)) for r in results],
        error=error,
        error_message=error_message,
        show_more=bool(query and hardcover_key),
    )


@router.get("/api/search/more", response_model=schemas.SearchOut)
def api_search_more(q: str = "", user: User = Depends(require_user)):
    query = q.strip()
    results, error = _open_library_results(query) if query else ([], False)
    return schemas.SearchOut(
        query=query, results=[schemas.SearchResultOut(**vars(r)) for r in results], error=error
    )
