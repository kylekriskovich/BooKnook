"""The one HTTP client for Grimmory's REST API: auth header, logging and error handling in one place."""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable, Optional

import httpx

logger = logging.getLogger("app.grimmory_api")

DEFAULT_TIMEOUT_SECONDS = 10.0

LOGIN_PATH = "/api/v1/auth/login"

# The one place Grimmory's address is configured, for every account BooKnook uses.
GRIMMORY_BASE_URL_ENV = "GRIMMORY_BASE_URL"


def configured_base_url() -> Optional[str]:
    return os.environ.get(GRIMMORY_BASE_URL_ENV) or None

# Error responses are logged with their body, cut to this many bytes before decoding.
_ERROR_BODY_LOG_LIMIT_BYTES = 500

_START_TIME_KEY = "booknook_request_start"

# Called with a token Grimmory rejected (401/403) so it stops being reused; set by grimmory_auth.
on_token_rejected: Optional[Callable[[str], None]] = None


class GrimmoryError(Exception):
    """A Grimmory request failed: unreachable, not configured, or answered with an error status."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code

    @property
    def is_auth_rejection(self) -> bool:
        return self.status_code in (401, 403)

    @classmethod
    def from_http_error(cls, exc: httpx.HTTPError, message: str) -> "GrimmoryError":
        status_code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        return cls(message, status_code=status_code)


def _truncate_body(content: bytes) -> str:
    truncated = len(content) > _ERROR_BODY_LOG_LIMIT_BYTES
    text = content[:_ERROR_BODY_LOG_LIMIT_BYTES].decode("utf-8", errors="replace").strip()
    return text + "... (truncated)" if truncated else text


def _on_request(request: httpx.Request) -> None:
    request.extensions[_START_TIME_KEY] = time.monotonic()


def _on_response(response: httpx.Response) -> None:
    start = response.request.extensions.get(_START_TIME_KEY)
    elapsed = f"{(time.monotonic() - start) * 1000:.0f}ms" if start is not None else "?"
    status = response.status_code
    request = response.request
    if status >= 400:
        try:
            response.read()
            body = _truncate_body(response.content)
        except httpx.HTTPError:
            body = "<unreadable>"
        log = logger.error if status >= 500 else logger.warning
        log("Grimmory %s %s -> %s (%s): %s", request.method, request.url, status, elapsed, body)
    else:
        logger.info("Grimmory %s %s -> %s (%s)", request.method, request.url, status, elapsed)


class GrimmoryClient:
    """One connection to Grimmory, optionally authenticated with a bearer token.

    Use as a context manager so several requests share a connection:
        with GrimmoryClient(base_url, token) as grimmory:
            books = grimmory.get_json("/api/v1/books", action="user-books fetch")
    Every failure surfaces as GrimmoryError, logged once.
    """

    def __init__(self, base_url: str, token: Optional[str] = None, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._timeout = timeout
        self._http: Optional[httpx.Client] = None

    def __enter__(self) -> "GrimmoryClient":
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=self._timeout,
            event_hooks={"request": [_on_request], "response": [_on_response]},
        )
        self._http.__enter__()
        return self

    def __exit__(self, *exc_info) -> None:
        http, self._http = self._http, None
        if http is not None:
            http.__exit__(*exc_info)

    def request(self, method: str, path: str, *, action: str, **kwargs: Any) -> httpx.Response:
        """Sends one request; `action` names it in the failure log, e.g. "book fetch for book 7"."""
        if self._http is None:
            with self:
                return self.request(method, path, action=action, **kwargs)
        if self.token:
            kwargs["headers"] = {**(kwargs.get("headers") or {}), "Authorization": f"Bearer {self.token}"}
        # Only forward what was given, so a request carries no empty params/json/headers.
        kwargs = {key: value for key, value in kwargs.items() if value is not None}
        try:
            response = getattr(self._http, method.lower())(path, **kwargs)
            response.raise_for_status()
            return response
        except httpx.HTTPError as exc:
            if not isinstance(exc, httpx.HTTPStatusError):  # status errors were logged by _on_response
                logger.warning("Grimmory %s failed: %s", action, exc)
            error = GrimmoryError.from_http_error(exc, f"Grimmory API request failed: {exc}")
            if error.is_auth_rejection and self.token and on_token_rejected is not None:
                on_token_rejected(self.token)
            raise error from exc

    def get_json(self, path: str, *, action: str, params: Optional[dict] = None) -> Any:
        return self.request("GET", path, action=action, params=params).json()

    def post(self, path: str, *, action: str, json: Any = None) -> httpx.Response:
        return self.request("POST", path, action=action, json=json)

    def put(self, path: str, *, action: str, json: Any = None) -> httpx.Response:
        return self.request("PUT", path, action=action, json=json)
