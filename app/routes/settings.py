"""Per-user settings: goal, Grimmory sync, shelf mirroring, spice level."""

from datetime import date
from typing import Optional
import os
import sqlite3

from fastapi import APIRouter, Depends

from app import library_check, schemas
from app.deps import client_today, get_db, require_user
from app.models import (
    get_goal,
    get_user,
    set_grimmory_refresh_token,
    set_pace_window,
    set_spice_level,
    set_sync_to_device_enabled,
    set_sync_to_device_shelf_id,
    set_want_to_read_shelf_id,
    upsert_goal,
    User,
)
from app.routes.common import editable_goal_year, to_goal_out, to_pace_out, user_pace
from app.sources.grimmory import api as grimmory_api, auth as grimmory_auth
from app.sources.grimmory.auth import GrimmoryLoginError
from app.sources.grimmory.client import GrimmoryError

router = APIRouter()

def _spice_labels() -> list[str]:
    """One label per chili level (0-5), derived from grimmory_api.RESTRICTION_TIERS so the UI
    text can never drift out of sync with the actual thresholds sync_restriction_level applies."""
    tiers = grimmory_api.RESTRICTION_TIERS
    labels = [f"All ages / {tiers[0]}+"]
    labels += [f"{tier}+" for tier in tiers[1:-1]]
    labels.append(f"{tiers[-1]}+ (everything)")
    return labels


# --- settings ---


@router.get("/api/settings", response_model=schemas.SettingsOut)
def api_settings(
    today: date = Depends(client_today),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    goal_year = today.year
    return schemas.SettingsOut(
        goal=to_goal_out(get_goal(db_connection, user.id, goal_year)),
        goal_year=goal_year,
        grimmory_admin_configured=grimmory_auth.is_configured(db_connection),
        spice_labels=_spice_labels(),
        spice_level=user.spice_level,
        has_grimmory_session=bool(user.grimmory_refresh_token),
        want_to_read_shelf_id=user.want_to_read_shelf_id,
        sync_to_device_enabled=user.sync_to_device_enabled,
        sync_to_device_shelf_id=user.sync_to_device_shelf_id,
        pace_window=user.pace_window,
        pace=to_pace_out(user_pace(db_connection, user, today)),
    )


@router.post("/api/settings/pace", response_model=Optional[schemas.PaceOut])
def api_settings_pace(
    payload: schemas.PaceWindowIn,
    today: date = Depends(client_today),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    set_pace_window(db_connection, user.id, payload.window)
    user.pace_window = payload.window
    return to_pace_out(user_pace(db_connection, user, today))


@router.post("/api/settings/goal", response_model=schemas.GoalOut)
def api_settings_goal(
    payload: schemas.GoalIn,
    today: date = Depends(client_today),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    year = editable_goal_year(payload.year, today)
    return to_goal_out(upsert_goal(db_connection, user.id, year, payload.target_count))


@router.post("/api/settings/sync", response_model=schemas.SyncResultOut)
def api_settings_sync(
    payload: schemas.SyncIn,
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    base_url = os.environ.get(grimmory_auth.GRIMMORY_BASE_URL_ENV)
    error = None
    access_token = None
    if not base_url:
        error = "Grimmory login is not configured"
    elif payload.password:
        try:
            access_token, refresh_token, expires_in = grimmory_auth.login(user.name, payload.password)
        except GrimmoryLoginError as exc:
            error = str(exc)
        else:
            # Locked for the same reason as /api/login - see grimmory_auth.refresh_lock.
            with grimmory_auth.refresh_lock(user.id):
                set_grimmory_refresh_token(db_connection, user.id, refresh_token)
                grimmory_auth.cache_access_token(user.id, access_token, expires_in)
    else:
        access_token = grimmory_auth.get_valid_access_token(db_connection, user)
        if access_token is None:
            error = "reconnect_needed"

    if access_token is not None:
        try:
            library_check.sync_user_reading_status(db_connection, user.id, base_url, access_token)
        except GrimmoryError as exc:
            error = str(exc)

    return schemas.SyncResultOut(error=error)


@router.get("/api/settings/shelves", response_model=schemas.ShelfOptionsOut)
def api_settings_shelves(
    user: User = Depends(require_user), db_connection: sqlite3.Connection = Depends(get_db)
):
    # Own route rather than folded into GET /api/settings, so a slow Grimmory only affects this.
    base_url = os.environ.get(grimmory_auth.GRIMMORY_BASE_URL_ENV)
    if not base_url:
        return schemas.ShelfOptionsOut(shelves=[], error="Grimmory login is not configured")

    access_token = grimmory_auth.get_valid_access_token(db_connection, user)
    if access_token is None:
        return schemas.ShelfOptionsOut(shelves=[], error="reconnect_needed")

    try:
        own_id = grimmory_api.get_own_grimmory_user_id(base_url, access_token)
        shelves = grimmory_api.list_own_shelves(base_url, access_token, own_id)
    except GrimmoryError as exc:
        return schemas.ShelfOptionsOut(shelves=[], error=str(exc))

    return schemas.ShelfOptionsOut(
        shelves=[
            schemas.ShelfOptionOut(id=shelf["id"], name=shelf["name"])
            for shelf in shelves
            if shelf.get("id") is not None and shelf.get("name") is not None
        ]
    )


@router.post("/api/settings/shelves", response_model=schemas.ShelfSyncSettingsOut)
def api_settings_shelves_update(
    payload: schemas.ShelfSyncSettingsIn,
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    # Pure local write - Grimmory itself rejects assigning to a shelf the user doesn't own, so a
    # stale/foreign shelf id self-corrects loudly on the next sync.
    set_want_to_read_shelf_id(db_connection, user.id, payload.want_to_read_shelf_id)
    set_sync_to_device_enabled(db_connection, user.id, payload.sync_to_device_enabled)
    set_sync_to_device_shelf_id(db_connection, user.id, payload.sync_to_device_shelf_id)

    current = get_user(db_connection, user.id)
    return schemas.ShelfSyncSettingsOut(
        want_to_read_shelf_id=current.want_to_read_shelf_id,
        sync_to_device_enabled=current.sync_to_device_enabled,
        sync_to_device_shelf_id=current.sync_to_device_shelf_id,
    )


@router.post("/api/settings/spice", response_model=schemas.SpiceResultOut)
def api_settings_spice(
    payload: schemas.SpiceIn,
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    level = max(0, min(len(grimmory_api.RESTRICTION_TIERS) - 1, payload.level))

    error = None
    try:
        admin_session = grimmory_auth.get_admin_session(db_connection)
    except GrimmoryError as exc:
        admin_session = None
        error = str(exc)

    if error is None and admin_session is None:
        error = "Ask your admin to set up the Grimmory service account first (/admin/settings)"
    elif error is None:
        admin_base_url, admin_token = admin_session
        try:
            grimmory_id = grimmory_api.find_grimmory_user_id(admin_base_url, admin_token, user.name)
            if grimmory_id is None:
                error = "Couldn't find your Grimmory account from the admin session"
            else:
                grimmory_api.sync_restriction_level(admin_base_url, admin_token, grimmory_id, level)
                set_spice_level(db_connection, user.id, level)
        except GrimmoryError as exc:
            error = str(exc)

    current = get_user(db_connection, user.id)
    return schemas.SpiceResultOut(spice_level=current.spice_level, error=error)
