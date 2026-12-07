"""Library backends: everything that talks to an external library server lives under here.
TBR_LIBRARY_SOURCE picks one per deployment; only "grimmory" exists so far (plan section 3.6)."""

from __future__ import annotations

import os
from typing import Optional

from app.models import get_grimmory_admin_settings, get_library_settings
from app.sources.auth import AuthProvider
from app.sources.base import Account, LibrarySource

LIBRARY_SOURCE_ENV = "TBR_LIBRARY_SOURCE"
SUPPORTED_SOURCES = ("grimmory",)


def source_name() -> str:
    name = os.environ.get(LIBRARY_SOURCE_ENV, "grimmory")
    if name not in SUPPORTED_SOURCES:
        raise RuntimeError(f"{LIBRARY_SOURCE_ENV}={name!r} is not supported; use one of {SUPPORTED_SOURCES}")
    return name


def _account(settings) -> Optional[Account]:
    if settings and settings.username and settings.password:
        return Account(settings.username, settings.password)
    return None


def get_source(db_connection) -> Optional[LibrarySource]:
    """The configured library source, or None when its server address isn't set."""
    source_name()
    from app.sources.grimmory.client import configured_base_url
    from app.sources.grimmory.source import GrimmorySource

    base_url = configured_base_url()
    if not base_url:
        return None
    return GrimmorySource(
        base_url,
        sync_account=_account(get_library_settings(db_connection)),
        admin_account=_account(get_grimmory_admin_settings(db_connection)),
    )


def get_auth_provider() -> AuthProvider:
    source_name()
    from app.sources.grimmory.source import GrimmoryAuthProvider

    return GrimmoryAuthProvider()
