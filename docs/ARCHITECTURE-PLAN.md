# BooKnook backend: target architecture and restructure plan

Status: **draft for approval** (updated 2026-12-07). Nothing here is implemented yet.

## 1. What this plan is built around

### What users value (keep and protect)
- **TBR list with month predictions.**
- **Reading calendar**: the display and feel.
- **Combined reading sessions** across ebook, audiobook and physical.
- For the admin: the **books-to-acquire list**, and **Sync to Device** (KOReader shelf), which means a device is set up once and books arrive without manual downloads.

### What users complain about (fix)
- Stats feel wrong or off.
- Reading speed is inconsistent (the calendar disagrees with estimated finish).
- Not enough valuable stats; book detail page is thin; burndown chart isn't useful.
- Goals are set-and-forget: nothing highlights them.
- (Admin) Backend is disjointed, not built from small reusable pieces, lacks abstraction.

### Decisions (2026-12-07)
| Topic | Decision |
|---|---|
| Users | Every user on the Grimmory server, about 7–10 people |
| Features | All kept: shared TBR + acquire list, stats + calendar, shelf mirroring, physical tracking, audiobook pairing (used actively) |
| Grimmory | Source of truth for reading status. Write-backs kept: shelf mirroring, finish-date edits, paired-edition finish push, spice/content limits |
| Accounts | Users log in as themselves; **one** admin-level service account for catalog, covers and content limits |
| Admin access | Checked in the app (`TBR_ADMIN_USERNAME`) |
| Derived numbers | Computed during background sync and stored; pages only read |
| Reading day | Book **with** sessions: days a session moved progress. Book **without** sessions: every day in its started→finished span. Calendar "actively reading" bar: always the span |
| Audiobooks in pace | Page-equivalent: listening progress % × the book's page count |
| Pace window | **User setting**: last 30 days · last 90 days · yearly average · this time last year |
| Goals | Per year, past years archived with a year-in-review; monthly breakdown |
| Migration | Auto-upgrade or one-time script, always with a backup |
| Roadmap | Stabilise; leave room for more stats and more formats/sources |

## 2. Root cause

The backend has no shared model of **"what did this person read, and when"**. Each feature answers that question itself, from different inputs:

| Feature | How it measures reading today |
|---|---|
| Calendar Days Read / Best Streak | Every day in a book's span, read or not |
| Calendar Pages | Book length spread over its span; an unfinished book is treated as finished today (overcounts) |
| Stats Total pages read | Book length spread over its span, finished books only |
| Stats Avg pages per month, Reading speed | Real session data |
| Book Pages per day | Whole book length ÷ days since starting, even if 10% read |
| Book Estimated Completion | Session progress between first and last session; ignores idle days since |
| TBR month predictions | Book length ÷ span, for books finished in the last 90 days |

Inputs also drift: `started_at` is only corrected from real sessions when someone opens that book's page, and ebook, audiobook and physical progress use different page bases. That is why numbers disagree, and it is the same fragmentation that makes the code hard to follow: three copies of "collect sessions", 19 hand-written Grimmory calls, five tables for editions and sessions.

## 3. Core abstractions

### 3.1 Reading ledger (`domain/ledger.py`)
One function builds, per user, a **daily record of page-equivalents read per book**. Every stat, the calendar, predictions and goals read from it. Nothing else computes pages or pace.

Rules:
1. **One progress line per book.** For each book, merge all editions' sessions in time order and track the **highest progress reached so far** (the existing "high-water mark" rule). Pages read on a day = increase in that line × the book's page count. Reading the same chapter as ebook and audiobook is never counted twice.
2. **Sources and length.** Every edition's progress is a %: ebook and audiobook from sessions, physical from pages ÷ physical page count. Page-equivalents = % × **book length**, which is the user's physical page count if they own the book physically, else the book's `page_count`.
3. **Books without sessions** spread their page count evenly over their started→finished span, flagged `estimated`.
4. **Reading day** = a day with pages > 0 under rules 1–3.
5. **Time.** Session durations are kept alongside, for pages-per-hour and listening time.

### 3.2 Pace (`domain/pace.py`)
`pace(user, today) -> pages per calendar day`, using the user's chosen window:
- **Last 30 days / Last 90 days**: ledger pages in the window ÷ days in the window.
- **Yearly average**: pages this calendar year ÷ days elapsed this year.
- **This time last year**: pages in the same 90 days one year earlier, starting from today's date, so it reflects seasonal habits.

If the chosen window has no data, it falls back to the next window that does, and the UI says which one was used.

Everything that predicts uses this one number:
- estimated finish = remaining pages ÷ pace
- TBR month predictions
- goal monthly breakdown and year-end projection

### 3.3 Editions and sessions
One `editions` table and one `reading_sessions` table (section 5). A typed `Session` replaces the Grimmory-shaped dicts.

### 3.4 Grimmory boundary
`sources/grimmory/client.py`: one `GrimmoryClient` with get/post/put, logging, one `GrimmoryError`, and automatic token eviction on 401/403. `grimmory/api.py` holds typed wrappers. Nothing outside `sources/grimmory/` makes HTTP calls to Grimmory.

### 3.5 Grimmory adapter (`sources/grimmory/adapter.py`)
Most of today's complexity is workarounds for how Grimmory stores data. The adapter is the **only** place that knows about them. It turns Grimmory data into BooKnook's own shape, **book → editions → sessions**, and the rest of the app never sees Grimmory quirks.

**Library layout.** Ebook and audiobook are **separate Grimmory books**, and an admin pairs them by hand in `/admin` (layout 1). Merging both files into one Grimmory book was tried and caused duplicate "currently reading" entries, a race on progress %, and wrong metadata. Grimmory keeps one read status and progress record per book, while sessions carry `bookType`. The adapter's output (editions) doesn't depend on the layout, so a merged-layout reader can be added later without changes elsewhere.

**Rules (each one documented and tested in one place):**
| Grimmory quirk | Rule |
|---|---|
| Ebook and audiobook are separate books | Manual pairing creates an `editions` row; the pair is one BooKnook book |
| Audio sessions fragmented (many rows, same start time) | BooKnook stores the raw rows unchanged and merges same-start/same-format rows **when reading** them. An in-progress stretch just re-merges on the next sync. The "group duplicates" button and its hard-delete go away. **BooKnook never edits Grimmory's session data** |
| Audio sessions have no `progressDelta` | Use `endProgress` when present; otherwise spread the audiobook's progress across its sessions by duration (verify during step 7) |
| Status is per Grimmory book | BooKnook status = **finished if any edition is READ**; the finish push then sets the other edition READ in Grimmory |
| Started date | **Manual edit → Grimmory `dateStarted` → first session with progress in any edition (incl. physical)** |
| Finished date | **Manual edit → Grimmory `dateFinished` → the time BooKnook first sees the book become READ** (recorded once, never moved), so opening a finished ebook days later doesn't shift it |
| WONT_READ / ABANDONED | Entry moves to a new **Abandoned** shelf; its pages still count in the ledger and calendar; the user can remove it from that shelf |
| Page counts missing or font-dependent | Book length = the book's `page_count` (admin fills it in when missing); a user who owns the physical copy uses their **physical page count** instead (3.1 rule 2) |

### 3.6 Pluggable library backend (decided 2026-12-07)
BooKnook must be able to run on top of **Grimmory, another library server later, or no server at all** (physical books only). Only the Grimmory backend is built now; the interfaces are shaped so the others are one new module each.

**`AuthProvider`** (`sources/auth.py`)
- `grimmory`: today's login with Grimmory credentials; stores only the refresh token.
- `local` (later): a username and a hashed password stored in BooKnook.
- Selected per deployment with `TBR_LIBRARY_SOURCE` (`grimmory` | `none`).

**`LibrarySource`** (`sources/base.py`): the only way the rest of the app reaches a library.

| Operation | Grimmory | No backend |
|---|---|---|
| `catalog()` → owned books and editions | yes | empty, so every wanted book is "to acquire" |
| `sessions(user, edition)` | yes | none (physical sessions are always local) |
| `status(user, edition)` → status, started, finished | yes | none; set by hand |
| `cover(edition)` | yes | Open Library / Hardcover cover URL |
| `sync_shelf(user, kind, editions)` | yes (Want to Read, device) | not supported |
| `set_content_limit(user, level)` | yes (spice) | not supported |
| `mark_finished(user, edition)` | yes (paired finish push, finish-date edits) | not supported |

- Each source declares a **capabilities** set (`shelves`, `device_shelf`, `content_limits`, `sessions`, `write_back`). `GET /api/me` returns it and the frontend hides unsupported features.
- The 3.5 rules (fragment merging, status per edition, date fallbacks) live inside the Grimmory source, not in the interface.
- Physical tracking, manual dates, TBR order, goals, the ledger, pace, predictions, calendar and stats sit above the interface and work unchanged with any source.
- `editions.grimmory_id` becomes **`source_id`** (plus `source`), and `users.grimmory_refresh_token` becomes `users.source_credential`, so nothing in the schema is named after one backend.

**Later, not in this plan:** the `local` auth provider plus a `none` source, a first-run setup screen, and hiding Grimmory features (about 1–2 days). Another server later needs one new source module, sized by that server's API.

### 3.7 Feature behaviour (decided 2026-12-07)

**TBR predictions**
- A month marker means **the month you'll start this book**. The queue is walked in your order at your pace, one book at a time, since pace already covers parallel reading.
- Every book shows a plain month, however far out.
- **New: year-end line**, a divider in the queue marking which books you'll start this year, tied to the goal.

**Acquire list and Sync to Device**
- The acquire list is sorted by **soonest needed**: the earliest predicted start month across everyone who wants the book, shown as "needed by Mar".
- The device shelf **only adds books**. Books are removed by hand, because the KOReader plugin mirrors the shelf. A requested book that arrives goes onto the shelf once it's matched (already the case).
- Notifications (e.g. "now in library") come later. The model should leave room for them, but they aren't built now.

**Stats**
- Weekly tiles (first to build on the ledger):
  - pages this week vs your pace
  - current and best streak
  - goal progress vs where you should be today
  - time read across reading and listening
- Insights:
  - format mix (ebook / audio / physical)
  - pace trend by month
  - when you read (weekday and time of day)
  - year in review for archived years
- Layout: several tabs, including a **Time tab with This week / This month / This year / All time sections**; the other tabs hold the insights above.
- Sharing stats with other users comes later; stats stay private now, and the model shouldn't block sharing later.

## 4. Target module layout

```
app/
  main.py              app, lifespan, routers, SPA fallback
  deps.py              get_db, current_user, require_user, require_admin, client_today, owned_entry
  schemas.py           Pydantic models; validation lives here
  routes/              shelves · books · sessions · stats · calendar · goals · settings · search · admin
  sources/
    base.py            LibrarySource protocol + capabilities (3.6)
    auth.py            AuthProvider protocol
    grimmory/          client · auth (login, refresh, TokenStore) · api · adapter (3.5 rules)
  sync/                loop · catalog · reading_status · shelves · derived
  domain/
    sessions.py        Session type, loading all sessions for an entry
    ledger.py          daily page-equivalents per book (3.1)
    pace.py            pace windows (3.2)
    predictions.py     estimated finish, TBR months, goal projection
    stats.py           tiles built only from ledger + entries
    calendar.py        month grid and spans
    matching.py        fuzzy catalog matching
    dates.py
  db/
    connection.py      migrate() with PRAGMA user_version
    migrations/
    users.py books.py editions.py entries.py sessions.py goals.py settings.py catalog.py
```

Rules: only `sources/` talks to a library server, and the rest of the app uses only `LibrarySource`/`AuthProvider`; only `db/` writes SQL; only `domain/ledger.py` + `domain/pace.py` compute pages or pace; routes never write derived data (`sync/derived.py` does).

## 5. Data model sketch

```sql
users (id, name UNIQUE, view_preference, calendar_view_preference, onboarded,
       source_credential, spice_level,        -- was grimmory_refresh_token
       want_to_read_shelf_id,
       sync_to_device_enabled, sync_to_device_shelf_id,
       pace_window TEXT NOT NULL DEFAULT 'last_90')   -- NEW: last_30|last_90|year_avg|last_year

books (id, title, author, isbn UNIQUE, cover_url, cover_color, published_date, page_count)

-- NEW (done: migration 5, which also merged duplicate books sharing a Grimmory id):
-- replaces books.grimmory_book_id/manual_match_grimmory_id/format,
-- linked_editions and audiobook_pairings
editions (id, book_id → books, kind CHECK (kind IN ('ebook','audiobook')),
          source TEXT NOT NULL DEFAULT 'grimmory', source_id,   -- was grimmory_id
          format, manual INTEGER DEFAULT 0,
          UNIQUE (source, source_id), UNIQUE (book_id, kind))

entries (id, user_id, book_id, status,          -- wanted|reading|finished|abandoned
         sort_order, added_at,
         started_at, started_at_manual, finished_at, finished_at_manual,
         finished_at_first_seen,                  -- when sync first saw READ; never moved
         rating,
         owns_physical, physical_page_count, audiobook_progress_percent,
         progress_percent, predicted_month, estimated_finish,   -- derived, written by sync
         UNIQUE (user_id, book_id))

-- NEW: replaces cached_reading_sessions + physical_reading_sessions (done: migration 4).
-- final_session_caches stays as its own small table: "final" is tracked per source, not per entry.
reading_sessions (id, entry_id → entries, source CHECK (source IN ('ebook','audiobook','physical')),
                  grimmory_session_id, start_time, end_time, duration_seconds,
                  start_progress, end_progress, progress_delta, start_page, end_page,
                  deleted_at, UNIQUE (entry_id, source, grimmory_session_id))

-- NEW: the ledger, rebuilt by sync for a user whenever their sessions change
daily_reading (user_id, day, entry_id, pages REAL, seconds INTEGER, estimated INTEGER,
               PRIMARY KEY (user_id, day, entry_id))

goals (id, user_id, year INTEGER NOT NULL, target_count, created_at, UNIQUE (user_id, year))

settings (key PRIMARY KEY, value)   -- replaces 4 single-row config tables

library_catalog (unchanged cache)
```

Storing the ledger (`daily_reading`) makes the calendar, stats and goal pages simple reads and keeps every page consistent with the last sync.

## 6. Plan

### Phase A: foundation (no visible changes except fixes)
| # | Step | Effort |
|---|---|---|
| 0 | Backup command in SETUP.md; `PRAGMA user_version` migrations with today's schema as migration 1 | 1–2 h |
| 1 | **Per-year goals** (`goals.year`, existing goals backfilled to 2026, 2026 kept when 2027 starts). Needed before 2027-01-01 | 2–3 h |
| 2 | `sources/` package: `LibrarySource` + `AuthProvider` interfaces with capabilities; Grimmory source (client, TokenStore, typed API); remove TEMPORARY token logging; Grimmory URL from env only | 6–9 h |
| 3 | One service account + `settings` table | 2 h |
| 4 | `require_admin`; split `main.py` into `routes/`; `owned_entry`/`client_today` deps; validation in schemas | 3–4 h |
| 5 | `editions` + `reading_sessions` migration (with backup); drop the 5 old tables | 6–8 h |
| 6 | (Done except the `sync/` package and `_import_book`.) `sync/` package calling only `LibrarySource`; Grimmory adapter rules (3.5, each with a test); capabilities in `/api/me`, frontend hides unsupported features; Abandoned shelf; one `_import_book` helper; `started_at`/progress computed in sync; book GET read-only; drop the in-memory stats cache | 5–8 h |

### Phase B: one source of truth for reading (fixes the "stats feel wrong" feedback)
| # | Step | Effort |
|---|---|---|
| 7 | `domain/ledger.py` + `daily_reading` table, rebuilt in sync; tests with hand-built session timelines (overlapping editions, audiobook-only, no-session books) | 5–7 h |
| 8 | `domain/pace.py` with the four windows + user setting in Settings; estimated finish and TBR predictions switch to it | 3–4 h |
| 9 | Calendar and Stats tiles rebuilt on the ledger; consistent labels and formats; delete the 8 old formulas | 4–5 h |

### Phase C: features users asked for (each its own small PR, after A and B)
| # | Feature | Built from |
|---|---|---|
| 10 | (Done.) **Goals page**: year selector, monthly breakdown (books + pages per month vs the goal's monthly share), year-in-review for archived years | ledger + goals |
| 11 | (Done.) **Book detail**: replace the burndown with daily pages read plus a projected finish line from your pace; per-edition contribution (ebook / audio / physical); session timeline; **"find your spot": current progress shown as a page in your physical copy** | ledger + pace |
| 12 | (Done.) **Stats page**: Time tab (week / month / year / all time) with the weekly tiles; insight tabs for format mix, pace trend and when you read (3.7) | ledger + pace |
| 13 | (Done.) **TBR year-end line** and **acquire list sorted by soonest needed** | predictions |

Rough totals: Phase A 25–36 h, Phase B 12–16 h, Phase C sized per feature. Steps 0–1 can ship this week on their own.

## 7. Open questions
1. **Audiobook session progress**: see the 3.5 table; check real data during step 7.
2. **"Yearly average"**: this calendar year so far (assumed above), or the last 365 days?
3. **"This time last year"**: the 90 days starting at today's date a year ago (assumed above), or the same calendar month last year?
4. **Comment format**: keep the `# Function Name / Description / Parameters / Returns` blocks CLAUDE.md requires, or switch to type hints + one-line docstrings as files move?
5. **Missing design docs**: code cites `DESIGN-multi-edition-refactor.md`, `SPEC.md` and "Decision 2/5/6/8/9", none of which are in the repo. Add them, or point those comments at this document?
6. ~~**Service account privilege**~~: decided 2026-12-07, the admin account does the catalog sync too (it sees the same 319 books as the old sync account).
7. **Physical as an edition**: kept per user on `entries` in this sketch; say so before step 5 if you'd rather model it as a third edition kind.
