# Signing in to Grimmory: users' own login and refresh-token sessions (get_valid_access_token),
# the read-only sync account and the admin account. The REST calls themselves live in api.py.

from __future__ import annotations

import logging
import os
import threading
import time
from collections import defaultdict
from typing import Optional

from app.sources.grimmory import client as grimmory_client
from app.sources.grimmory.client import GRIMMORY_BASE_URL_ENV, LOGIN_PATH, GrimmoryClient, GrimmoryError
from app.models import User, get_grimmory_admin_settings, get_user, set_grimmory_refresh_token

logger = logging.getLogger(__name__)

REFRESH_PATH = "/api/v1/auth/refresh"

# Grimmory's ApiError.INVALID_CREDENTIALS maps to 400, but Spring Security's filter chain usually
# rejects bad credentials first and returns 401 instead - treat both as "bad credentials".
INVALID_CREDENTIALS_STATUSES = {400, 401}

# Per-user lock guarding get_valid_access_token - Grimmory's refresh tokens rotate on use, so
# concurrent refreshes for the same user would otherwise race.
_refresh_locks: "defaultdict[int, threading.Lock]" = defaultdict(threading.Lock)


# Function Name: refresh_lock
# Description: The same per-user lock get_valid_access_token uses internally, exposed so callers
#   writing a refresh/access token directly (see app/main.py) can hold it too. Not reentrant.
# Parameters:
# - user_id (int): Local user id to lock.
# Returns: threading.Lock
def refresh_lock(user_id: int) -> threading.Lock:
    return _refresh_locks[user_id]

# In-memory access-token cache, keyed by local user_id: (access_token, monotonic deadline). Avoids
# calling refresh() on every request when the existing token is still good for up to two hours.
_access_token_cache: "dict[int, tuple[str, float]]" = {}

# Guards _access_token_cache writes across FastAPI's threadpool and the sync loop. Separate from
# _refresh_locks so one user's refresh never blocks another's cache write.
_cache_lock = threading.Lock()

# Refreshed this long before Grimmory's own expiry, not right up against it.
_ACCESS_TOKEN_SAFETY_MARGIN_SECONDS = 5 * 60


# Function Name: cache_access_token
# Description: Caches a freshly-issued access token so the next get_valid_access_token call can
#   reuse it instead of calling refresh() again.
# Parameters:
# - user_id (int): Local user id.
# - access_token (str): The access token to cache.
# - expires_in (Optional[int]): Seconds until Grimmory considers this token expired - None skips
#   caching.
# Returns: None
def cache_access_token(user_id: int, access_token: str, expires_in: Optional[int]) -> None:
    with _cache_lock:
        if not expires_in or expires_in <= _ACCESS_TOKEN_SAFETY_MARGIN_SECONDS:
            _access_token_cache.pop(user_id, None)
            return
        _access_token_cache[user_id] = (
            access_token, time.monotonic() + expires_in - _ACCESS_TOKEN_SAFETY_MARGIN_SECONDS
        )


# Function Name: evict_access_token
# Description: Evicts a cached access token if Grimmory rejected it early (before our cached
#   deadline). Matches by token value since callers several layers down don't know which user it
#   belongs to.
# Parameters:
# - access_token (str): The access token that was rejected.
# Returns: None
def evict_access_token(access_token: str) -> None:
    with _cache_lock:
        stale_user_ids = [
            user_id
            for user_id, (cached_token, _deadline) in _access_token_cache.items()
            if cached_token == access_token
        ]
        for user_id in stale_user_ids:
            _access_token_cache.pop(user_id, None)


class GrimmoryLoginError(Exception):
    """Raised on any login/refresh failure. Message is safe to show directly to the user.
    rejected is False when Grimmory was unreachable or errored, so the stored session is still good."""

    def __init__(self, message: str, rejected: bool = True):
        super().__init__(message)
        self.rejected = rejected


# --- regular-user login/session ---

# Function Name: login
# Description: Validates a username/password against Grimmory.
# Parameters:
# - username (str): Grimmory username.
# - password (str): Grimmory password.
# Returns: Tuple of (access_token, refresh_token, expires_in_seconds) on success. expires_in_seconds
#   is None if Grimmory's response didn't include one (older/customized instance) - callers should
#   treat that as "don't cache" (see cache_access_token).
def login(username: str, password: str) -> tuple[str, str, Optional[int]]:
    # Password itself is never stored, only the refresh token.
    base_url = os.environ.get(GRIMMORY_BASE_URL_ENV)
    if not base_url:
        raise GrimmoryLoginError("Grimmory login is not configured")
    try:
        body = GrimmoryClient(base_url).post(
            LOGIN_PATH, action=f"login for user {username!r}", json={"username": username, "password": password}
        ).json()
    except GrimmoryError as exc:
        if exc.status_code in INVALID_CREDENTIALS_STATUSES:
            raise GrimmoryLoginError("Invalid username or password") from exc
        raise GrimmoryLoginError("Couldn't reach Grimmory — try again shortly") from exc
    return body["accessToken"], body["refreshToken"], body.get("expires")

# Function Name: refresh
# Description: Exchanges a refresh token for a new access/refresh token pair.
# Parameters:
# - base_url (str): Grimmory base URL.
# - refresh_token (str): Current refresh token.
# Returns: Tuple of (access_token, refresh_token, expires_in_seconds) - see login() for
#   expires_in_seconds' meaning.
def refresh(base_url: str, refresh_token: str) -> tuple[str, str, Optional[int]]:
    # Grimmory rotates and revokes the old refresh token on every call.
    try:
        body = GrimmoryClient(base_url).post(
            REFRESH_PATH, action="token refresh", json={"refreshToken": refresh_token}
        ).json()
    except GrimmoryError as exc:
        if exc.status_code is None or exc.status_code >= 500:
            raise GrimmoryLoginError("Couldn't reach Grimmory — try again shortly", rejected=False) from exc
        raise GrimmoryLoginError("Grimmory session expired") from exc
    return body["accessToken"], body["refreshToken"], body.get("expires")

# Function Name: get_valid_access_token
# Description: Returns a fresh Grimmory access token for a user using their stored refresh token.
# Parameters:
# - db_connection: Database connection.
# - user (User): The user to get an access token for.
# Returns: Access token string, or None if there's no stored session or it's no longer valid.
def get_valid_access_token(db_connection, user: User) -> Optional[str]:
    if not user.grimmory_refresh_token:
        return None
    base_url = os.environ.get(GRIMMORY_BASE_URL_ENV)
    if not base_url:
        return None

    # Cache check outside the lock so the common case never contends with it.
    cached = _access_token_cache.get(user.id)
    if cached is not None and time.monotonic() < cached[1]:
        return cached[0]

    # Re-reads from the DB after acquiring the lock rather than trusting the caller's possibly
    # stale user.grimmory_refresh_token.
    with _refresh_locks[user.id]:
        # Re-check now that we hold the lock - another thread may have already refreshed.
        cached = _access_token_cache.get(user.id)
        if cached is not None and time.monotonic() < cached[1]:
            return cached[0]

        current = get_user(db_connection, user.id)
        if current is None or not current.grimmory_refresh_token:
            return None
        try:
            access_token, new_refresh_token, expires_in = refresh(
                base_url, current.grimmory_refresh_token
            )
        except GrimmoryLoginError as exc:
            if not exc.rejected:
                return None  # Grimmory unreachable: keep the stored session for next time
            set_grimmory_refresh_token(db_connection, user.id, None)
            user.grimmory_refresh_token = None
            with _cache_lock:
                _access_token_cache.pop(user.id, None)
            return None

        set_grimmory_refresh_token(db_connection, user.id, new_refresh_token)
        user.grimmory_refresh_token = new_refresh_token
        cache_access_token(user.id, access_token, expires_in)
        return access_token

# --- service accounts: read-only sync account and admin account (spice scale) ---

# Function Name: login_service_account
# Description: Logs into Grimmory as the read-only sync account and returns an access token.
# Parameters:
# - base_url (str): Grimmory base URL.
# - username (str): Service account username.
# - password (str): Service account password.
# Returns: Access token (str), or None if the login fails.
def login_service_account(base_url: str, username: str, password: str) -> Optional[str]:
    try:
        return GrimmoryClient(base_url).post(
            LOGIN_PATH, action="service-account login", json={"username": username, "password": password}
        ).json()["accessToken"]
    except GrimmoryError:
        return None

# Function Name: is_configured
# Description: Checks if the Grimmory admin settings are configured.
# Parameters:
# - db_connection: Database connection.
# Returns: True if configured, False otherwise.
def is_configured(db_connection) -> bool:
    base_url = os.environ.get(GRIMMORY_BASE_URL_ENV)
    settings = get_grimmory_admin_settings(db_connection)
    return bool(base_url and settings and settings.username and settings.password)

# Function Name: get_admin_session
# Description: Retrieves an admin session for Grimmory.
# Parameters:
# - db_connection: Database connection.
# Returns: Tuple containing the base URL and admin access token, or None if not configured.
def get_admin_session(db_connection) -> Optional[tuple[str, str]]:
    base_url = os.environ.get(GRIMMORY_BASE_URL_ENV)
    settings = get_grimmory_admin_settings(db_connection)
    if not base_url or not settings or not settings.username or not settings.password:
        return None
    access_token = _admin_login(base_url, settings.username, settings.password)
    return base_url, access_token

# Function Name: _admin_login
# Description: Sends the request to Grimmory to log in as an admin.
# Parameters:
# - base_url (str): Grimmory base URL.
# - username (str): Admin username.
# - password (str): Admin password.
# Returns: Admin access token (str)
def _admin_login(base_url: str, username: str, password: str) -> str:
    # Refresh token is deliberately never persisted - this account only ever makes one call.
    return GrimmoryClient(base_url).post(
        LOGIN_PATH, action="admin login", json={"username": username, "password": password}
    ).json()["accessToken"]

grimmory_client.on_token_rejected = evict_access_token
