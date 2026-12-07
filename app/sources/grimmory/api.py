"""Grimmory's REST endpoints, one function per call. Every request goes through GrimmoryClient."""

from __future__ import annotations

from datetime import date
from typing import Iterable, Optional

from app.sources.grimmory.client import LOGIN_PATH, GrimmoryClient, GrimmoryError

BOOKS_PATH = "/api/v1/books"
BOOK_PATH = "/api/v1/books/{book_id}"
COVER_PATH = "/api/v1/media/book/{book_id}/cover"
READING_SESSIONS_PATH = "/api/v1/reading-sessions/book/{book_id}"
READING_SESSIONS_PAGE_SIZE = 100
SHELVES_PATH = "/api/v1/shelves"
SHELF_BOOKS_PATH = "/api/v1/shelves/{shelf_id}/books"
BOOKS_SHELVES_PATH = "/api/v1/books/shelves"
BOOK_PROGRESS_PATH = "/api/v1/books/progress"
USERS_PATH = "/api/v1/users"
USERS_ME_PATH = "/api/v1/users/me"
CONTENT_RESTRICTIONS_PATH = "/api/v1/users/{user_id}/content-restrictions"

# Index = chili count (0-5); RESTRICTION_TIERS[level + 1] is the ageRating threshold to exclude.
# Level 5 removes the restriction entirely.
RESTRICTION_TIERS = [6, 10, 13, 16, 18, 21]

# Function Name: fetch_catalog_books
# Description: Logs in as the read-only sync account and fetches the full book list.
# Parameters:
# - base_url (str): Grimmory base URL.
# - username (str): Sync account username.
# - password (str): Sync account password.
# Returns: (access_token, raw book payloads) - the token is reused for cover downloads.
def fetch_catalog_books(base_url: str, username: str, password: str) -> tuple[str, list[dict]]:
    with GrimmoryClient(base_url) as grimmory:
        # No token persistence - a fresh login happens on every call.
        grimmory.token = grimmory.post(
            LOGIN_PATH, action="service-account login", json={"username": username, "password": password}
        ).json()["accessToken"]
        books = grimmory.get_json(BOOKS_PATH, action="catalog fetch", params={"stripForListView": "true"})
    return grimmory.token, books

# Function Name: fetch_user_books
# Description: Fetches a user's own Grimmory book list using their own access token.
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): The user's own access token (not the read-only sync account).
# Returns: Raw book payloads for the user's library (list[dict])
def fetch_user_books(base_url: str, access_token: str) -> list[dict]:
    # Includes readStatus/dateFinished (no stripForListView, unlike fetch_catalog).
    return GrimmoryClient(base_url, access_token).get_json(BOOKS_PATH, action="user-books fetch")

# Function Name: fetch_book
# Description: Fetches one book's full payload by Grimmory id, for the calling user - used to
#   read primaryFile.id (needed for update_book_progress_percent) since BooKnook
#   doesn't otherwise persist a book's file id, only its book id.
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): The calling user's own access token.
# - grimmory_book_id (int): Grimmory's own id for the book.
# Returns: Raw book payload (dict)
def fetch_book(base_url: str, access_token: str, grimmory_book_id: int) -> dict:
    return GrimmoryClient(base_url, access_token).get_json(
        BOOK_PATH.format(book_id=grimmory_book_id), action=f"book fetch for book {grimmory_book_id}"
    )

# Function Name: fetch_reading_sessions_for_book
# Description: Fetches every reading session Grimmory has recorded for one book, for the calling
#   user, walking all pages.
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): The calling user's own access token.
# - grimmory_book_id (int): Grimmory's own id for the book.
# Returns: Concatenated raw session list across all pages (list[dict])
def fetch_reading_sessions_for_book(
    base_url: str, access_token: str, grimmory_book_id: int
) -> list[dict]:
    sessions: list[dict] = []
    with GrimmoryClient(base_url, access_token) as grimmory:
        page = 0
        while True:
            body = grimmory.get_json(
                READING_SESSIONS_PATH.format(book_id=grimmory_book_id),
                action=f"reading-sessions fetch for book {grimmory_book_id}",
                params={"page": page, "size": READING_SESSIONS_PAGE_SIZE},
            )
            sessions.extend(body.get("content") or [])
            page += 1
            # Nested Page format ({"content": [...], "page": {"totalPages": N}}), not flat -
            # getting this wrong silently truncates results (confirmed in production).
            total_pages = (body.get("page") or {}).get("totalPages") or 0
            if page >= total_pages:
                break
    return sessions

# Function Name: list_own_shelves
# Description: Fetches the calling user's own Grimmory shelves (never someone else's public ones).
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): The calling user's own access token.
# - own_grimmory_user_id (int): The calling user's own Grimmory numeric id (see
#   get_own_grimmory_user_id).
# Returns: Raw shelf payloads owned by this user (list[dict])
def list_own_shelves(base_url: str, access_token: str, own_grimmory_user_id: int) -> list[dict]:
    # GET /api/v1/shelves returns own + public shelves mixed, no server-side owner filter.
    shelves = GrimmoryClient(base_url, access_token).get_json(SHELVES_PATH, action="shelves fetch")
    return [shelf for shelf in shelves if shelf.get("userId") == own_grimmory_user_id]

# Function Name: _shelf_name_key
# Description: Normalizes a shelf name for matching, to agree with Grimmory's case-insensitive
#   duplicate check.
# Parameters:
# - name (str): Raw shelf name.
# Returns: Normalized name (str)
def _shelf_name_key(name: str) -> str:
    return name.strip().casefold()

# Function Name: get_or_create_shelf_by_name
# Description: Idempotent get-or-create for a Grimmory shelf, keyed by name.
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): The calling user's own access token.
# - own_grimmory_user_id (int): The calling user's own Grimmory numeric id.
# - name (str): Shelf name to find or create.
# Returns: The shelf's Grimmory id (int)
def get_or_create_shelf_by_name(
    base_url: str, access_token: str, own_grimmory_user_id: int, name: str
) -> int:
    # GET-then-POST rather than relying on Grimmory's SHELF_ALREADY_EXISTS (409) - also means a
    # shelf the user already made under this name is silently adopted.
    target_key = _shelf_name_key(name)

    def find_existing() -> Optional[int]:
        for shelf in list_own_shelves(base_url, access_token, own_grimmory_user_id):
            if shelf.get("id") is not None and _shelf_name_key(shelf.get("name") or "") == target_key:
                return shelf["id"]
        return None

    existing = find_existing()
    if existing is not None:
        return existing
    try:
        body = GrimmoryClient(base_url, access_token).post(
            SHELVES_PATH, action=f"create shelf {name!r}", json={"name": name, "publicShelf": False}
        ).json()
    except GrimmoryError as exc:
        if exc.status_code != 409:
            raise
        # Lost a create race against a concurrent sync for the same user: adopt that shelf.
        existing = find_existing()
        if existing is not None:
            return existing
        raise GrimmoryError(f"Grimmory reported shelf {name!r} already exists but it isn't visible yet")
    if body.get("id") is None:
        raise GrimmoryError(f"Grimmory created shelf {name!r} but returned no id")
    return body["id"]

# Function Name: fetch_shelf_books
# Description: Fetches every book currently on a Grimmory shelf.
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): The calling user's own access token.
# - shelf_id (int): Grimmory's own id for the shelf.
# Returns: Raw book payloads (list[dict]), same shape as fetch_user_books' response.
def fetch_shelf_books(base_url: str, access_token: str, shelf_id: int) -> list[dict]:
    return GrimmoryClient(base_url, access_token).get_json(
        SHELF_BOOKS_PATH.format(shelf_id=shelf_id), action=f"shelf-books fetch for shelf {shelf_id}"
    )

# Function Name: assign_book_shelves
# Description: Batched shelf-membership assign/unassign for one or more books.
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): The calling user's own access token.
# - book_ids (set[int]): Grimmory book ids to apply the assign/unassign sets to.
# - shelves_to_assign (set[int]): Shelf ids to add every book in book_ids to.
# - shelves_to_unassign (set[int]): Shelf ids to remove every book in book_ids from.
# Returns: None
def assign_book_shelves(
    base_url: str,
    access_token: str,
    book_ids: Iterable[int],
    shelves_to_assign: Iterable[int] = frozenset(),
    shelves_to_unassign: Iterable[int] = frozenset(),
) -> None:
    # shelves_to_assign/unassign apply uniformly to every book_id, not per-book - issue one call
    # per distinct (assign-set, unassign-set) combination.
    if not book_ids:
        return
    GrimmoryClient(base_url, access_token).post(
        BOOKS_SHELVES_PATH,
        action="assign-book-shelves",
        json={
            "bookIds": list(book_ids),
            "shelvesToAssign": list(shelves_to_assign),
            "shelvesToUnassign": list(shelves_to_unassign),
        },
    )

# Function Name: fetch_book_cover
# Description: Downloads a book's cover image from Grimmory.
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): Access token to authenticate the request.
# - grimmory_book_id: Grimmory's own id for the book.
# Returns: (content bytes, content_type) tuple, or None if there's no cover or the request fails.
def fetch_book_cover(
    base_url: str, access_token: str, grimmory_book_id
) -> Optional[tuple[bytes, str]]:
    # Grimmory only serves covers behind a short-lived JWT, so this downloads once and the caller
    # serves the bytes back out from local disk from then on.
    try:
        response = GrimmoryClient(base_url, access_token).request(
            "GET", COVER_PATH.format(book_id=grimmory_book_id), action=f"cover fetch for book {grimmory_book_id}"
        )
    except GrimmoryError:
        return None  # no cover (404) or unreachable; already logged
    return response.content, response.headers.get("content-type", "image/jpeg")

# --- write-backs, user lookups and content restrictions ---

# Function Name: update_book_finished_date
# Description: Best-effort write-back of a book's finished date to Grimmory.
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): Calling user's own Grimmory access token.
# - grimmory_book_id (int): Grimmory's numeric id for the book.
# - finished_at (date): The finished date to set.
# Returns: None
def update_book_finished_date(
    base_url: str, access_token: str, grimmory_book_id: int, finished_at: date
) -> None:
    # Callers must swallow GrimmoryError and keep the local edit regardless.
    GrimmoryClient(base_url, access_token).post(
        BOOK_PROGRESS_PATH,
        action=f"book-progress update for book {grimmory_book_id}",
        json={"bookId": grimmory_book_id, "dateFinished": f"{finished_at.isoformat()}T00:00:00Z"},
    )

# Function Name: update_book_progress_percent
# Description: Best-effort write-back that sets a book's read progress to a percentage. Grimmory
#   derives readStatus from this itself (ReadingProgressService.calculateReadStatus) and
#   auto-sets dateFinished the moment it crosses into READ - there's no separate "mark as read"
#   field to set. Used to push a paired edition to 100%/READ when its sibling finishes (they're
#   the same underlying book, split into two Grimmory records only because Grimmory's own
#   audiobook/ebook pairing is broken - see app.models.audiobook_pairings).
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): Calling user's own Grimmory access token.
# - grimmory_book_id (int): Grimmory's numeric id for the book.
# - book_file_id (int): Grimmory's id for that book's primary file (book.primaryFile.id).
# - percent (float): Progress percentage to set (0-100).
# Returns: None
def update_book_progress_percent(
    base_url: str, access_token: str, grimmory_book_id: int, book_file_id: int, percent: float
) -> None:
    # Callers must swallow GrimmoryError and keep the local edit regardless.
    GrimmoryClient(base_url, access_token).post(
        BOOK_PROGRESS_PATH,
        action=f"book-progress-percent update for book {grimmory_book_id}",
        json={
            "bookId": grimmory_book_id,
            "fileProgress": {"bookFileId": book_file_id, "progressPercent": percent},
        },
    )

# Function Name: get_own_grimmory_user_id
# Description: Returns the calling user's own Grimmory numeric user id.
# Parameters:
# - base_url (str): Grimmory base URL.
# - access_token (str): Calling user's own Grimmory access token.
# Returns: Grimmory user id (int)
def get_own_grimmory_user_id(base_url: str, access_token: str) -> int:
    # Needed because GET /api/v1/shelves returns own + public shelves mixed, with no owner filter.
    try:
        body = GrimmoryClient(base_url, access_token).get_json(USERS_ME_PATH, action="/users/me request")
    except ValueError as exc:
        # A non-JSON body, e.g. an HTML error page from a proxy in front of Grimmory.
        raise GrimmoryError(f"Grimmory API returned an invalid response: {exc}") from exc
    user_id = body.get("id") if isinstance(body, dict) else None
    if user_id is None:
        raise GrimmoryError("Grimmory API response for /users/me is missing 'id'")
    return user_id

# Function Name: find_grimmory_user_id
# Description: Sends the request to Grimmory to retrieve a user's ID based on their username.
# Parameters:
# - base_url (str): Grimmory base URL.
# - admin_token (str): Admin Account Auth token.
# - username (str): Username of the user.
# Returns: User ID (int) or None if not found.
def find_grimmory_user_id(base_url: str, admin_token: str, username: str) -> Optional[int]:
    for user in GrimmoryClient(base_url, admin_token).get_json(USERS_PATH, action="users list request"):
        if user.get("username") == username:
            return user.get("id")
    return None

# Function Name: get_content_restrictions
# Description: Sends the request to Grimmory to retrieve a user's content restrictions.
# Parameters:
# - base_url (str): Grimmory base URL.
# - admin_token (str): Admin Account Auth token.
# - user_id (int): Current user's id.
# Returns: List of content restrictions (list[dict])
def get_content_restrictions(base_url: str, admin_token: str, user_id: int) -> list[dict]:
    return GrimmoryClient(base_url, admin_token).get_json(
        CONTENT_RESTRICTIONS_PATH.format(user_id=user_id), action=f"content-restrictions GET for user {user_id}"
    )

# Function Name: put_content_restrictions
# Description: Sends the request to Grimmory to update a user's content restrictions.
# Parameters:
# - base_url (str): Grimmory base URL.
# - admin_token (str): Admin Account Auth token.
# - user_id (int): Current user's id.
# - restrictions (list[dict]): List of content restrictions to apply.
# Returns: None
def put_content_restrictions(
    base_url: str, admin_token: str, user_id: int, restrictions: list[dict]
) -> None:
    GrimmoryClient(base_url, admin_token).put(
        CONTENT_RESTRICTIONS_PATH.format(user_id=user_id),
        action=f"content-restrictions PUT for user {user_id}",
        json=restrictions,
    )

# Function Name: sync_restriction_level
# Description: Updates a user's content restrictions based on their preferred "spice" level.
# Parameters:
# - base_url (str): Grimmory base URL.
# - admin_token (str): Admin Account Auth token.
# - user_id (int): Current user's id.
# - restriction_level (int): Current Restriction level.
# Returns: None
def sync_restriction_level(
    base_url: str, admin_token: str, user_id: int, restriction_level: int
) -> None:
    # GET-merge-PUT: Grimmory's PUT replaces a user's entire restriction list wholesale.
    user_restrictions = get_content_restrictions(base_url, admin_token, user_id)
    kept = [
        rec
        for rec in user_restrictions
        if not (rec.get("restrictionType") == "AGE_RATING" and rec.get("mode") == "EXCLUDE")
    ]

    if restriction_level < len(RESTRICTION_TIERS) - 1:
        threshold = RESTRICTION_TIERS[restriction_level + 1]
        kept.append(
            {
                "userId": user_id,
                "restrictionType": "AGE_RATING",
                "mode": "EXCLUDE",
                "value": str(threshold),
            }
        )

    put_content_restrictions(base_url, admin_token, user_id, kept)
