# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Book Knook ("BooKnook") — a shared to-be-read/reading tracker that layers on top of a
[Grimmory](../grimmory-tools/grimmory/) (self-hosted library, BookLore-family) instance. There's no
independent user store or book catalog of its own: every user logs in with their real Grimmory
username/password, and reading status (Currently Reading / Finished) is derived automatically from
each user's Grimmory reading sessions rather than set by hand. Internal env vars/cookie names still
say `TBR_*` (To Be Read) from before the app was renamed — that's expected, not a bug.

Two parts: a FastAPI JSON API in `app/` and a SvelteKit SPA in `frontend/`. In production they run
as **one process, one Docker image** — FastAPI serves the SvelteKit static build directly (see
`app/main.py`'s `spa_fallback`), so this stays a single self-hostable container alongside a Grimmory
instance, not a two-service deployment.

## Commands

```bash
# Backend (from repo root; note the `app.main:app` module path)
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
export TBR_SECRET_KEY=dev-secret GRIMMORY_BASE_URL=https://your-grimmory-instance
export TBR_ENVIRONMENT=test   # skips the background Grimmory sync loop, so a local instance
                              # can't overwrite real reading-status data
uvicorn app.main:app --reload

# Backend tests (pytest, no config file — just run from repo root)
pytest
pytest tests/test_api.py
pytest tests/test_api.py::test_api_login_success_sets_cookie_and_returns_me
pytest -k library_check

# Frontend (separate terminal; proxies /api, /covers, /health to the backend above — see
# frontend/vite.config.ts)
cd frontend
npm install --legacy-peer-deps   # openapi-typescript's peer range lags the TS version
npm run dev          # http://localhost:5173
npm run check         # svelte-check + TypeScript
npm run generate-api   # regenerate src/lib/api/schema.d.ts from the backend's live OpenAPI schema
                        # (needs the backend running on :8000) — re-run after touching
                        # app/schemas.py or the /api/* routes in app/routes/
npm run build          # static SPA output in frontend/build/ (adapter-static)

# Docker (production-shaped; builds the frontend in a Node stage). Secrets (TBR_SECRET_KEY,
# GRIMMORY_BASE_URL, TBR_ADMIN_USERNAME, TBR_PORT) come from .env, gitignored — copy
# .env.example to .env and fill in real values first.
cp .env.example .env
docker compose up -d --build
```

There is no lint/format/typecheck command configured for the backend. The frontend has
`npm run check` (svelte-check + TypeScript) but no separate lint/format step either. CI
(`.github/workflows/ci.yml`) runs exactly `pytest` and `npm run check` on PRs/pushes to `main` and
`develop`; branch protection requires both.

Other env vars (see `.env.example`): `TBR_TIMEZONE` (one IANA zone for the whole deployment, read
once at import in `app/dates.py` — restart after changing), `TBR_LOG_LEVEL`, `TBR_DB_PATH`.

## Architecture

### Backend (`app/`)

- **`main.py`** — creates the app, includes one `APIRouter` per file in `routes/`, runs
  migrations in `lifespan()` and serves `spa_fallback`, which serves the built SvelteKit app for everything that isn't `/api/*`,
  `/covers/*`, or `/health`. `spa_fallback` and the `/covers` StaticFiles mount are registered from
  inside `lifespan()`, not as module-level decorators — see that function's comment for why the
  ordering matters (a module-level `/{full_path:path}` route would register *before* `/covers` and
  shadow every cover-image request).
- **`routes/`** — the `/api/*` JSON routes, one module per area (`account`, `shelves`, `books`,
  `stats`, `settings`, `search`, `admin`); helpers shared by more than one live in `common.py`.
- **`deps.py`** — request dependencies: `get_db`, session-cookie signing/verification,
  `require_user` (401 via a raised `LoginRequired` + handler in `main.py`), `get_current_user`
  (returns `None` instead) and `require_admin` (403 unless the user is `TBR_ADMIN_USERNAME`).
- **`schemas.py`** — Pydantic request/response models for the API, mirroring the dataclasses in
  `models.py`. Secrets (`grimmory_refresh_token`, stored passwords/API keys) are never included in
  any response — settings endpoints only ever expose whether a secret is set
  (`password_set`/`hardcover_api_key_set`/`has_grimmory_session`), never the value.
- **`models.py`** — every CRUD function and the dataclasses. No ORM.
- **`migrations.py`** — the SQLite schema. `migrate()` runs on startup: it reads `PRAGMA
  user_version`, backs the database up to `backups/` beside it, then runs each pending entry of the
  append-only `MIGRATIONS` list once. `BASELINE_SCHEMA_SQL` (migration 1) is frozen and holds the
  column comments. To change the schema, append a new migration function, never edit an old one.
  `python -m app.migrations backup` takes a manual backup.
- **`sources/`** — everything that talks to a library server. `base.py` defines the
  `LibrarySource` protocol and its `Capability` set, `auth.py` the `AuthProvider` protocol, and
  `get_source()`/`get_auth_provider()` pick the backend (`TBR_LIBRARY_SOURCE`, only `grimmory` so
  far). Only `/api/login` goes through the interfaces yet; the other callers move in plan step 6
  (`docs/ARCHITECTURE-PLAN.md`). Under `sources/grimmory/`:
  - **`client.py`** — `GrimmoryClient`, the only HTTP client for Grimmory: bearer token, one log
    line per call and one error type, `GrimmoryError` (`status_code`, `is_auth_rejection`). A
    token Grimmory rejects (401/403) is evicted from the access-token cache by the client itself.
  - **`api.py`** — one function per Grimmory REST endpoint (books, sessions, shelves, covers,
    progress write-backs, content restrictions).
  - **`auth.py`** — signing in: users' login and the refresh-token dance (`get_valid_access_token`,
    lock-per-user since Grimmory rotates/revokes on every use), plus the service account.
  - **`source.py`** — `GrimmorySource`/`GrimmoryAuthProvider`, thin adapters over `api.py`/`auth.py`.
- **`library_check.py`** — catalog sync with the service account (catalog cache refresh +
  fuzzy ownership matching via `rapidfuzz`) and, via `sync_user_reading_status`, applies a logged-in user's own Grimmory reading status onto their local
  shelves. Also runs the app's only background task, `run_periodic_sync` (started in `main.py`'s
  lifespan, skipped when `TBR_ENVIRONMENT=test`), which loops forever syncing every known user's
  reading status and then the catalog. Sync's last pass fetches each entry's sessions into
  `reading_sessions` and recomputes its started date and progress (`refresh_entry_sessions`); a
  settled finished entry's sessions are final and never refetched. Pages never call Grimmory for
  sessions: they read storage via `entry_sessions`, and local edits call `recompute_entry`.
- **`domain/ledger.py`** — the reading ledger: page-equivalents and time per entry per day, on one
  high-water progress line across editions. Known positions (ebook/physical end %, 100 at the
  finish, Grimmory's current audiobook %) set the distance; the sessions between two of them share
  it by minutes. Listening has no position in Grimmory, and ebook `progressDelta` includes skipping
  ahead, so neither is trusted; typed-in physical pages are. Pure; stored in `daily_reading` by
  `library_check.recompute_entry`.
- **`domain/pace.py`** — pages per day over the reader's chosen window (`users.pace_window`, set in
  Settings), from the ledger. The one pace behind estimated finish and TBR month markers
  (`routes/common.py:user_pace`).
- **`stat_tiles.py` / `reading_calendar.py`** — pure functions over `TBREntryDetail` + raw Grimmory
  session dicts that build the stats/calendar pages' tiles/heatmap/burndown-chart data (the actual
  SVG/chart rendering is client-side now — see `frontend/src/lib/utils/burndown.ts`). No I/O.
- **`metadata.py` / `hardcover.py`** — external book-search providers (Open Library, optional
  Hardcover API) used only when adding a *new* book not already in the Grimmory catalog.
- **`cover_color.py`** — samples an average color from a book's cover image, cached on `books.cover_color`.
- **`dates.py`** — shared instant/date parsing for the "...Z"-suffixed-or-bare-ISO strings Grimmory
  and this app both produce; also the single `longest_consecutive_run` streak algorithm reused by
  both stat modules.

### Frontend (`frontend/`)

SvelteKit, `adapter-static` in SPA mode (`ssr = false` in the root `+layout.ts`, `fallback:
'index.html'` in `vite.config.ts`) — every route is client-rendered, since the production build has
no Node server behind it, only FastAPI serving static files. Route groups: `(auth)/login` is the
only ungated page; `(app)/*` requires a session (its `+layout.ts` redirects to `/login` otherwise);
`admin/*` additionally requires `is_admin` (its `+layout.ts` redirects everyone else to `/`). Typed
API access goes through `src/lib/api/client.ts` (`openapi-fetch` + generated `schema.d.ts`) — never
hand-write a `fetch` call to `/api/*`, regenerate the schema instead if a type is missing. Several
pages replicate the old app's CSS-only view toggles (`app.css`'s `#view-spine:checked ~ ...`
sibling-selector pattern) by rendering both variants and letting a hidden radio input's `checked`
state pick one — see `(app)/+layout.svelte` and `CalendarSection.svelte`.

### Two kinds of Grimmory account — don't conflate them

1. **Each reader's own credentials** (`sources/grimmory/auth.py`'s `login`) — used for sign-in and
   reading status/session data scoped to that person. Password is never stored; only the rotating
   refresh token is persisted (`users.grimmory_refresh_token`). Access tokens are cached in memory
   per user (`_access_token_cache`) so not every request burns a refresh.
2. **One admin-level service account** (`service_account.*` keys in the `settings` table,
   configured at `/admin/settings`) — BooKnook's own login for the periodic catalog fetch, cover
   downloads and the spice scale's content restrictions. Logs in fresh on every call.

Both use `GRIMMORY_BASE_URL`. Deployment-wide configuration lives in the key/value `settings`
table (`models.get_setting`/`set_settings`), not in per-feature tables.

### `/admin` is for `TBR_ADMIN_USERNAME` only

`routes/admin.py`'s router depends on `require_admin`, so every `/api/admin/*` call needs a session
whose username equals `TBR_ADMIN_USERNAME` (401 without a session, 403 otherwise; if the variable is
unset nobody is admin). Tests sign in as the admin with the `as_admin` fixture in
`tests/test_api.py`. A reverse-proxy rule on `/admin` is still fine as a second layer.

### Books and editions

A `books` row is BooKnook's book; its Grimmory copies are `editions` rows (`kind` ebook/audiobook,
`source_id` = Grimmory book id, `manual` when an admin matched or paired it). Each Grimmory book
belongs to at most one local book (`UNIQUE (source, source_id)`), so create books from Grimmory with
`library_check.get_or_create_book_for_catalog_entry`, never `create_book` directly — that's what
stopped the duplicate copies of issue #22. `Book.grimmory_book_id`/`format` come from the book's main
(ebook) edition; an audiobook pairing is that book's audiobook edition (`models.pair_audiobook`).
All sessions live in `reading_sessions`, told apart by `source` (ebook/audiobook/physical).

### Data provenance convention

Several `books`/`tbr_entries` columns are always overwritten from Grimmory on sync and never
user-editable (`page_count`, `rating`, a book's editions, `finished_at` when Grimmory has its own
`dateFinished`), while others are local-only and can diverge (`started_at` unless
`started_at_manual` is set). When touching sync logic or the dates form, check the column comment in
`migrations.py`'s `BASELINE_SCHEMA_SQL` (and any later migration touching it) first — it documents
which side owns each field and why.

### PWA

`vite-plugin-pwa` generates the service worker/manifest/precache list at build time (see
`vite.config.ts`'s `VitePWA(...)` block) — static assets are precached and content-hashed, so a
stale-JS-after-deploy problem can't happen the way it could with a hand-maintained precache list.
`/api/*` and `/covers/*` are explicitly excluded from precaching/navigation fallback (`NetworkOnly`)
so shelves and covers never go stale or leak between users sharing a device. `index.html` itself is
served with `Cache-Control: no-cache` by `spa_fallback` in `main.py`, since it's the one URL that
never changes across deploys yet must always reference the current content-hashed bundle.

## Comment conventions

Keep comments short. A one-line `#`/`//` "why" comment is fine when something is genuinely
non-obvious (a hidden constraint, a workaround, a cross-file dependency); multi-line paragraphs
stacking several justifications are not — trim to the one sentence that actually matters and trust
the PR description for the rest. This applies to docstrings (`"""..."""`) just as much as line
comments — a docstring ballooning into a justification essay is the same problem, not an exception.
The structured function-header blocks already used in `app/*.py` (`# Function Name: ... /
# Description: ... / # Parameters: ... / # Returns: ...`) keep their exact format — never collapse
them into prose or drop a field — but each field's content should still be as concise as the
format allows; trim a bloated `# Description:` the same way you would any other comment.

## Testing conventions

Backend tests use FastAPI's `TestClient` against the real `app` object with a per-test SQLite DB
(`monkeypatch.setenv("TBR_DB_PATH", str(tmp_path / "test.db"))`) and a fake `TBR_SECRET_KEY`/
`GRIMMORY_BASE_URL` — see the `client` fixture at the top of `tests/test_api.py`. Route tests
monkeypatch Grimmory at the function level (e.g. `monkeypatch.setattr(grimmory_auth, "login", ...)`,
where `grimmory_auth` is `app.sources.grimmory.auth`); tests of the Grimmory calls themselves use
the `fake_grimmory` fixture in `tests/conftest.py` (an `httpx.MockTransport`). Reuse that fixture pattern for new route tests instead of
inventing a new one. There is no automated frontend test suite yet — verify UI changes in a real
browser (e.g. via the `run` skill) against a locally running backend.
