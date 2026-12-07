"""The contract every library backend meets; the rest of BooKnook should reach a library only
through it (callers move over in plan step 6). See docs/ARCHITECTURE-PLAN.md section 3.6."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Iterable, Optional, Protocol


class Capability(str, Enum):
    """Optional features a backend may support; the UI hides what the active source lacks."""

    SESSIONS = "sessions"  # reading sessions recorded by the server
    COVERS = "covers"
    SHELVES = "shelves"  # mirrored Want to Read shelf
    DEVICE_SHELF = "device_shelf"  # KOReader "Sync to Device" shelf
    CONTENT_LIMITS = "content_limits"  # spice scale
    WRITE_BACK = "write_back"  # finish dates / progress pushed to the server


@dataclass(frozen=True)
class Account:
    """A service account BooKnook signs in with on its own (never a reader's credentials)."""

    username: str
    password: str


class LibrarySource(Protocol):
    """A library server. `credential` is a reader's access token from their AuthProvider.

    Payloads are still the server's raw dicts; step 6 replaces them with BooKnook types.
    Calls fail with the source's own error type; the Grimmory one is GrimmoryError.
    """

    name: str
    capabilities: frozenset[Capability]

    def catalog(self) -> list[dict]: ...

    def user_books(self, credential: str) -> list[dict]: ...

    def sessions(self, credential: str, edition_id: int) -> list[dict]: ...

    def cover(self, credential: Optional[str], edition_id: int) -> Optional[tuple[bytes, str]]: ...

    def sync_shelf(
        self, credential: str, shelf_id: int, add: Iterable[int] = (), remove: Iterable[int] = ()
    ) -> None: ...

    def set_finished_date(self, credential: str, edition_id: int, finished_on: date) -> None: ...

    def mark_finished(self, credential: str, edition_id: int) -> None: ...

    def set_content_limit(self, username: str, level: int) -> None: ...
