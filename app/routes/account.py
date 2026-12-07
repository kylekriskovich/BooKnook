"""Sign-in, the current user, onboarding and view preferences."""

import logging
import os
import sqlite3
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse

from app import library_check, schemas, sources
from app.deps import (
    COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    client_today,
    get_current_user,
    get_db,
    is_admin,
    require_user,
    sign_session_cookie,
)
from app.models import (
    get_user,
    set_calendar_view_preference,
    set_onboarded,
    set_view_preference,
    upsert_goal,
    User,
)
from app.routes.common import editable_goal_year
from app.sources.grimmory import auth as grimmory_auth
from app.sources.grimmory.auth import GrimmoryLoginError
from app.sources.grimmory.client import GrimmoryError

logger = logging.getLogger(__name__)
router = APIRouter()

def _to_me_out(user: User) -> schemas.MeOut:
    return schemas.MeOut(
        id=user.id,
        name=user.name,
        view_preference=user.view_preference,
        calendar_view_preference=user.calendar_view_preference,
        onboarded=user.onboarded,
        spice_level=user.spice_level,
        is_admin=is_admin(user),
        capabilities=sorted(c.value for c in sources.active_capabilities()),
    )


# --- auth ---


@router.post("/api/login", response_model=schemas.MeOut)
def api_login(payload: schemas.LoginIn, db_connection: sqlite3.Connection = Depends(get_db)):
    # response_model is for OpenAPI's benefit - the raw JSONResponse below (needed to also set
    # the session cookie) bypasses FastAPI's automatic response_model serialization.
    auth_provider = sources.get_auth_provider()
    try:
        user = auth_provider.login(db_connection, payload.username, payload.password)
    except GrimmoryLoginError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    base_url = os.environ.get(grimmory_auth.GRIMMORY_BASE_URL_ENV)
    access_token = auth_provider.access_credential(db_connection, user)
    if base_url and access_token:
        try:
            library_check.sync_user_reading_status(db_connection, user.id, base_url, access_token)
        except GrimmoryError as exc:
            logger.exception("Grimmory reading-status sync failed")

    response = JSONResponse(_to_me_out(user).model_dump(mode="json"))
    response.set_cookie(
        COOKIE_NAME,
        sign_session_cookie(user.id),
        max_age=SESSION_MAX_AGE_SECONDS,
        samesite="lax",
        httponly=True,
    )
    return response


@router.post("/api/logout", status_code=204)
def api_logout():
    response = Response(status_code=204)
    response.delete_cookie(COOKIE_NAME)
    return response


@router.get("/api/me")
def api_me(user: Optional[User] = Depends(get_current_user)) -> "schemas.MeOut | None":
    return _to_me_out(user) if user is not None else None


@router.post("/api/onboarding", response_model=schemas.MeOut)
def api_onboarding(
    payload: schemas.OnboardingIn,
    today: date = Depends(client_today),
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    if payload.target_count is not None and payload.target_count > 0:
        year = editable_goal_year(payload.year or today.year, today)
        upsert_goal(db_connection, user.id, year, payload.target_count)
    set_onboarded(db_connection, user.id)
    return _to_me_out(get_user(db_connection, user.id))


# --- preferences ---


@router.post("/api/preferences/view", status_code=204)
def api_set_view_preference(
    payload: schemas.ViewPreferenceIn,
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    set_view_preference(db_connection, user.id, payload.view)
    return Response(status_code=204)


@router.post("/api/preferences/calendar-view", status_code=204)
def api_set_calendar_view_preference(
    payload: schemas.CalendarViewPreferenceIn,
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    set_calendar_view_preference(db_connection, user.id, payload.view)
    return Response(status_code=204)
