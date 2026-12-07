"""Request dependencies shared by every route: DB connection, session cookie, current user."""

import hashlib
import hmac
import os
import sqlite3
import time
from datetime import date
from typing import Optional

from fastapi import Depends, HTTPException, Request

from app import dates
from app.models import TBREntry, get_connection, get_tbr_entry, get_user, User

COOKIE_NAME = "tbr_user_id"
SECRET_KEY_ENV = "TBR_SECRET_KEY"
ADMIN_USERNAME_ENV = "TBR_ADMIN_USERNAME"

# 30 days — matches Grimmory's own refresh-token lifetime (see app/sources/grimmory/auth.py).
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 30


def _secret_key() -> bytes:
    key = os.environ.get(SECRET_KEY_ENV)
    if not key:
        raise RuntimeError(f"{SECRET_KEY_ENV} must be set (used to sign session cookies)")
    return key.encode()


def sign_session_cookie(user_id: int, issued_at: "int | None" = None) -> str:
    """Cookie is "<user_id>.<issued_at>.<hmac>"; issued_at is signed so it can't be extended,
    letting _verify_session_cookie enforce SESSION_MAX_AGE_SECONDS server-side."""
    if issued_at is None:
        issued_at = int(time.time())
    payload = f"{user_id}.{issued_at}"
    signature = hmac.new(_secret_key(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def _verify_session_cookie(value: str) -> "int | None":
    parts = value.split(".")
    if len(parts) != 3:
        return None
    user_id_str, issued_at_str, signature = parts
    expected = hmac.new(
        _secret_key(), f"{user_id_str}.{issued_at_str}".encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        user_id, issued_at = int(user_id_str), int(issued_at_str)
    except ValueError:
        return None
    if time.time() - issued_at > SESSION_MAX_AGE_SECONDS:
        return None
    return user_id


def _user_from_cookie(request: Request, db_connection: sqlite3.Connection) -> Optional[User]:
    cookie_value = request.cookies.get(COOKIE_NAME)
    if cookie_value is None:
        return None
    user_id = _verify_session_cookie(cookie_value)
    if user_id is None:
        return None
    return get_user(db_connection, user_id)


def get_db():
    """One DB connection per request, closed when it finishes. FastAPI caches this across every
    `Depends(get_db)` in the request, so multiple dependencies never open a second connection."""
    db_connection = get_connection()
    try:
        yield db_connection
    finally:
        db_connection.close()


def get_current_user(
    request: Request, db_connection: sqlite3.Connection = Depends(get_db)
) -> Optional[User]:
    return _user_from_cookie(request, db_connection)


class LoginRequired(Exception):
    """Raised by require_user when there's no valid session. Caught by the exception handler
    below and turned into a 401 — every route that depends on require_user is under /api/*, so a
    JSON client is always what's on the other end."""


def require_user(user: Optional[User] = Depends(get_current_user)) -> User:
    if user is None:
        raise LoginRequired()
    return user


def is_admin(user: User) -> bool:
    """Whether `user` is TBR_ADMIN_USERNAME, the only account allowed into /admin."""
    admin_username = os.environ.get(ADMIN_USERNAME_ENV)
    return bool(admin_username) and user.name == admin_username


def require_admin(user: User = Depends(require_user)) -> User:
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="Admin only")
    return user


def owned_entry(
    entry_id: int, user: User = Depends(require_user), db_connection: sqlite3.Connection = Depends(get_db)
) -> TBREntry:
    """The path's TBR entry, or 404 when it doesn't exist or belongs to someone else."""
    entry = get_tbr_entry(db_connection, entry_id)
    if entry is None or entry.user_id != user.id:
        raise HTTPException(status_code=404, detail="Not found")
    return entry


def resolve_client_today(raw: str) -> date:
    """Parses the browser's "YYYY-MM-DD" local date, falling back to TBR_TIMEZONE's today when
    missing or malformed; the server's clock can be a day off from the viewer's (app/dates.py)."""
    parsed = dates.parse_date(raw) if raw else None
    return parsed if parsed is not None else dates.today_local()


def client_today(today: str = "") -> date:
    """Dependency form of resolve_client_today for routes taking a `today` query parameter."""
    return resolve_client_today(today)

