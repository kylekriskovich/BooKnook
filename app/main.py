"""FastAPI JSON API backing the BooKnook SvelteKit frontend (see frontend/) — also serves that
frontend's static production build in this same process (see FRONTEND_DIST / spa_fallback)."""

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import library_check, migrations
from app.deps import LoginRequired
from app.models import get_connection
from app.routes import account, admin, books, goals, search, settings, shelves, stats

# Function Name: _resolve_log_level_name
# Description: Validates a TBR_LOG_LEVEL value against logging's level names, falling back to
#   INFO so a typo'd env var doesn't crash the app at import time.
# Parameters:
# - raw (str): Raw TBR_LOG_LEVEL env var value, already uppercased.
# Returns: A valid logging level name (str)
def _resolve_log_level_name(raw: str) -> str:
    return raw if raw in logging.getLevelNamesMapping() else "INFO"


# Configured explicitly so app.* loggers (see app/sources/grimmory/client.py) show INFO by default.
logging.basicConfig(
    level=_resolve_log_level_name(os.environ.get("TBR_LOG_LEVEL", "INFO").upper()),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

APP_DIR = os.path.dirname(__file__)
# SvelteKit adapter-static build output, COPY'd here by the Dockerfile. Absent in backend-only dev.
FRONTEND_DIST = os.path.join(os.path.dirname(APP_DIR), "frontend-dist")
ENVIRONMENT_ENV = "TBR_ENVIRONMENT"


async def spa_fallback(full_path: str) -> FileResponse:
    """Serves a real build file if `full_path` matches one, else index.html for client-side
    routing. Registered from lifespan(), not as a module decorator — see that comment for why."""
    if full_path.startswith("api/") or full_path.startswith("covers/"):
        raise HTTPException(status_code=404, detail="Not found")

    if full_path:
        candidate = os.path.abspath(os.path.join(FRONTEND_DIST, full_path))
        # Path-traversal guard - only serve a file inside the build output.
        if candidate.startswith(os.path.abspath(FRONTEND_DIST) + os.sep) and os.path.isfile(candidate):
            return FileResponse(candidate)

    response = FileResponse(os.path.join(FRONTEND_DIST, "index.html"))
    # index.html must always revalidate so it picks up the current content-hashed bundle.
    response.headers["Cache-Control"] = "no-cache"
    return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    db_connection = get_connection()
    try:
        migrations.migrate(db_connection)
    finally:
        db_connection.close()

    # Mounted here, not at import time, so it picks up TBR_DB_PATH as configured at real startup.
    app.mount("/covers", StaticFiles(directory=library_check.covers_dir()), name="covers")

    # Registered after /covers - Starlette matches routes in registration order, and
    # spa_fallback's /{full_path:path} would otherwise shadow /covers/* if registered first.
    if os.path.isdir(FRONTEND_DIST):
        app.mount("/_app", StaticFiles(directory=os.path.join(FRONTEND_DIST, "_app")), name="frontend-app")
        icons_dir = os.path.join(FRONTEND_DIST, "icons")
        if os.path.isdir(icons_dir):
            app.mount("/icons", StaticFiles(directory=icons_dir), name="frontend-icons")
        app.add_api_route("/{full_path:path}", spa_fallback, methods=["GET"], include_in_schema=False)

    # TBR_ENVIRONMENT=test marks a non-production instance (e.g. running locally alongside the
    # real deployment) so its background sync never fires and can't stomp on real reading state.
    sync_task = None
    if os.environ.get(ENVIRONMENT_ENV, "live").strip().lower() != "test":
        sync_task = asyncio.create_task(library_check.run_periodic_sync())

    yield

    if sync_task is not None:
        sync_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sync_task


app = FastAPI(title="BooKnook", lifespan=lifespan)
for _module in (account, admin, books, goals, search, settings, shelves, stats):
    app.include_router(_module.router)


@app.exception_handler(LoginRequired)
async def _login_required_handler(request: Request, exc: LoginRequired) -> JSONResponse:
    return JSONResponse({"detail": "Not authenticated"}, status_code=401)


@app.get("/health")
def health():
    return {"status": "ok"}
