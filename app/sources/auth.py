"""How readers sign in. Grimmory credentials today; a local password store later (plan 3.6)."""

from __future__ import annotations

from typing import Optional, Protocol

from app.models import User


class AuthProvider(Protocol):
    name: str

    def login(self, db_connection, username: str, password: str) -> User:
        """Checks the credentials, stores the session and returns the (possibly new) user.
        Raises an error whose message is safe to show the reader."""
        ...

    def access_credential(self, db_connection, user: User) -> Optional[str]:
        """A credential the LibrarySource accepts for this reader, or None if signed out."""
        ...
