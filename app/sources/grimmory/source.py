"""Grimmory as a LibrarySource and AuthProvider: thin adapters over api.py and auth.py."""

from __future__ import annotations

from datetime import date
from typing import Iterable, Optional

from app.models import User, get_or_create_user, set_grimmory_refresh_token
from app.sources.base import Account, Capability
from app.sources.grimmory import api, auth
from app.sources.grimmory.client import GrimmoryError


class GrimmorySource:
    name = "grimmory"
    capabilities = frozenset(Capability)  # Grimmory supports everything BooKnook uses

    def __init__(self, base_url: str, sync_account: Optional[Account] = None, admin_account: Optional[Account] = None):
        self.base_url = base_url.rstrip("/")
        self.sync_account = sync_account
        self.admin_account = admin_account

    def catalog(self) -> list[dict]:
        if self.sync_account is None:
            raise GrimmoryError("Grimmory sync account is not configured")
        _token, books = api.fetch_catalog_books(self.base_url, self.sync_account.username, self.sync_account.password)
        return books

    def user_books(self, credential: str) -> list[dict]:
        return api.fetch_user_books(self.base_url, credential)

    def sessions(self, credential: str, edition_id: int) -> list[dict]:
        return api.fetch_reading_sessions_for_book(self.base_url, credential, edition_id)

    def cover(self, credential: Optional[str], edition_id: int) -> Optional[tuple[bytes, str]]:
        if credential is None and self.sync_account is not None:
            credential = auth.login_service_account(self.base_url, self.sync_account.username, self.sync_account.password)
        if credential is None:
            return None
        return api.fetch_book_cover(self.base_url, credential, edition_id)

    def sync_shelf(self, credential: str, shelf_id: int, add: Iterable[int] = (), remove: Iterable[int] = ()) -> None:
        add, remove = set(add), set(remove)
        if add:
            api.assign_book_shelves(self.base_url, credential, add, shelves_to_assign={shelf_id})
        if remove:
            api.assign_book_shelves(self.base_url, credential, remove, shelves_to_unassign={shelf_id})

    def set_finished_date(self, credential: str, edition_id: int, finished_on: date) -> None:
        api.update_book_finished_date(self.base_url, credential, edition_id, finished_on)

    def mark_finished(self, credential: str, edition_id: int) -> None:
        # Grimmory has no "mark read" field: 100% progress makes it set READ and dateFinished itself.
        file_id = (api.fetch_book(self.base_url, credential, edition_id).get("primaryFile") or {}).get("id")
        if file_id is None:
            raise GrimmoryError(f"Grimmory book {edition_id} has no primary file to mark finished")
        api.update_book_progress_percent(self.base_url, credential, edition_id, file_id, 100.0)

    def set_content_limit(self, username: str, level: int) -> None:
        if self.admin_account is None:
            raise GrimmoryError("Grimmory admin account is not configured")
        token = auth._admin_login(self.base_url, self.admin_account.username, self.admin_account.password)
        grimmory_user_id = api.find_grimmory_user_id(self.base_url, token, username)
        if grimmory_user_id is None:
            raise GrimmoryError(f"No Grimmory account named {username!r}")
        api.sync_restriction_level(self.base_url, token, grimmory_user_id, level)


class GrimmoryAuthProvider:
    name = "grimmory"

    def login(self, db_connection, username: str, password: str) -> User:
        access_token, refresh_token, expires_in = auth.login(username, password)  # raises GrimmoryLoginError
        user = get_or_create_user(db_connection, username)
        # Locked so a concurrent get_valid_access_token/refresh() can't clobber this fresh login.
        with auth.refresh_lock(user.id):
            set_grimmory_refresh_token(db_connection, user.id, refresh_token)
            auth.cache_access_token(user.id, access_token, expires_in)
        user.grimmory_refresh_token = refresh_token
        return user

    def access_credential(self, db_connection, user: User) -> Optional[str]:
        return auth.get_valid_access_token(db_connection, user)
