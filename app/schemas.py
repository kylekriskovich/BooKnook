"""Pydantic response models for the JSON API (see the /api/* routes in app/routes/).

Mirrors the dataclasses in app/models.py and the ad hoc dicts stat_tiles/reading_calendar return,
giving them a stable typed shape for the frontend. Secrets (grimmory_refresh_token, stored
passwords/API keys) are never included — settings responses only ever expose whether one is set."""

from __future__ import annotations

from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

from app import dates


class MeOut(BaseModel):
    id: int
    name: str
    view_preference: str
    calendar_view_preference: str
    onboarded: bool
    spice_level: int
    is_admin: bool
    capabilities: list[str]  # app.sources.base.Capability values the library supports


class BookOut(BaseModel):
    id: int
    title: str
    author: Optional[str] = None
    isbn: Optional[str] = None
    cover_url: Optional[str] = None
    published_date: Optional[str] = None
    page_count: Optional[int] = None
    cover_color: Optional[str] = None


class TBREntryOut(BaseModel):
    id: int
    status: str
    added_at: str
    book: BookOut
    owned: Optional[bool] = None
    has_paired_audiobook: Optional[bool] = None
    finished_at: Optional[str] = None
    started_at: Optional[str] = None
    started_at_manual: bool = False
    rating: Optional[int] = None
    owns_physical: bool = False
    physical_page_count: Optional[int] = None
    predicted_month: Optional[str] = None
    predicted_finish: Optional[date] = None  # wanted queue only; drives the year-end line


class PhysicalReadingSessionOut(BaseModel):
    id: int
    start_time: str
    end_time: str
    start_page: int
    end_page: int


class SessionLogEntryOut(BaseModel):
    """One row of the book detail page's merged, newest-first session log - ebook/audiobook rows
    come from reading_sessions with id = Grimmory's own session id, physical rows with id = the
    row's own id. `source` disambiguates the id space for
    the delete action, since the two are otherwise unrelated integers. `pages` is exact for
    physical (end_page - start_page), an estimate from progress_delta * book.page_count for ebook
    (same method as stat_tiles.session_page_delta), and always None for audiobook - Grimmory
    never tracks audiobook position in pages."""
    source: Literal["ebook", "audiobook", "physical"]
    id: int
    start_time: str
    end_time: Optional[str] = None
    duration_seconds: Optional[int] = None
    end_progress: Optional[float] = None
    progress_delta: Optional[float] = None
    start_page: Optional[int] = None
    end_page: Optional[int] = None
    pages: Optional[int] = None


class ShelfOut(BaseModel):
    status: str
    label: str
    entries: list[TBREntryOut]


class HomeOut(BaseModel):
    shelves: list[ShelfOut]


class GoalOut(BaseModel):
    id: int
    year: int
    target_count: int


class StatTileOut(BaseModel):
    label: str
    value: str
    sub: Optional[str] = None


class StatTileGroupsOut(BaseModel):
    overview: list[StatTileOut]
    averages: list[StatTileOut]
    highlights: list[StatTileOut]


class StatPeriodOut(BaseModel):
    key: str  # week, month, year, all
    title: str
    tiles: list[StatTileOut]


class InsightBarOut(BaseModel):
    key: str
    label: str
    value: float  # pages, or seconds for time of day
    display: str


class MonthInsightOut(BaseModel):
    month: int
    label: str
    pages: float
    pages_per_day: float
    ebook: float
    audiobook: float
    physical: float


class StatsOut(BaseModel):
    year: int
    # Years with a goal or a finished book, plus the current year; newest first.
    years: list[int]
    goal: Optional[GoalOut] = None
    finished_count: int
    tile_groups: StatTileGroupsOut
    periods: list[StatPeriodOut] = []  # relative to today, whichever year is shown
    formats: list[InsightBarOut] = []  # pages by edition over the year shown
    months: list[MonthInsightOut] = []
    weekdays: list[InsightBarOut] = []
    times_of_day: list[InsightBarOut] = []


class GoalBookOut(BaseModel):
    entry_id: int
    title: str
    cover_url: Optional[str] = None


class GoalMonthOut(BaseModel):
    month: int
    label: str
    books: list[GoalBookOut]
    pages: int
    estimated: bool
    cumulative_books: int
    # The goal's share up to the end of this month; None without a goal.
    target_cumulative: Optional[int] = None
    future: bool


class GoalPageOut(BaseModel):
    year: int
    years: list[int]
    is_current: bool
    goal: Optional[GoalOut] = None
    finished_count: int
    months: list[GoalMonthOut]
    # Year in review, once the year is over.
    review: list[StatTileOut]


class BookDayOut(BaseModel):
    date: date
    pages: float  # page-equivalents gained that day
    # The same, by edition; all zero when `estimated` (spread over the span, no sessions).
    ebook: float = 0
    audiobook: float = 0
    physical: float = 0
    estimated: bool = False


class EditionShareOut(BaseModel):
    source: str  # ebook | audiobook | physical
    pages: int
    seconds: int


class BookDetailOut(BaseModel):
    entry: TBREntryOut
    # Time-spent-by-medium tiles stay split; audiobook_tiles is empty if unpaired.
    tiles: list[StatTileOut]
    audiobook_tiles: list[StatTileOut] = []
    progress_percent: Optional[float] = None
    # Book length the ledger uses: the physical copy's page count when owned, else page_count.
    length: Optional[int] = None
    estimated_page: Optional[int] = None
    # "Find your spot": current progress as a page of the reader's own physical copy.
    physical_page: Optional[int] = None
    days: list[BookDayOut] = []
    editions: list[EditionShareOut] = []
    projected_finish: Optional[date] = None


class CalendarBookOut(BaseModel):
    id: int
    title: str
    cover_url: Optional[str] = None
    cover_color: Optional[str] = None


class BookSpanOut(BaseModel):
    """One book's active date range within the requested month — the calendar's unit of data.
    DayCellOut entries below reference these by entry_id rather than embedding a copy per day, so
    the frontend builds one lookup map instead of re-parsing a book's details on every cell it
    appears in."""

    entry_id: int
    book: CalendarBookOut
    status: str
    start: date
    end: date
    lane: int


class DayCellOut(BaseModel):
    """active/cover/bar mirror reading_calendar.DayCell's active_spans/cover_spans/bar_spans,
    computed server-side and referenced here by entry_id instead of embedding BookSpan objects.
    bar_entry_ids preserves interior None gaps — never trimmed shorter than the highest occupied
    lane + 1."""

    date: date
    in_month: bool
    is_today: bool
    is_future: bool
    active_entry_ids: list[int]
    cover_entry_ids: list[int]
    bar_entry_ids: list[Optional[int]]


class CalendarOut(BaseModel):
    year: int
    month: int
    month_label: str
    prev_month: str
    next_month: str
    calendar_view: str
    spans: list[BookSpanOut]
    grid: list[list[DayCellOut]]
    tiles: list[StatTileOut]


class SearchResultOut(BaseModel):
    title: str
    author: Optional[str] = None
    isbn: Optional[str] = None
    cover_url: Optional[str] = None
    published_date: Optional[str] = None
    grimmory_id: Optional[int] = None


class SearchOut(BaseModel):
    query: str
    results: list[SearchResultOut]
    error: bool = False
    error_message: Optional[str] = None
    show_more: bool = False


class PaceOut(BaseModel):
    pages_per_day: float
    window: str  # the window used; differs from pace_window after a fallback
    label: str


class PaceWindowIn(BaseModel):
    window: Literal["last_30", "last_90", "year_average", "last_year"]


class SettingsOut(BaseModel):
    goal: Optional[GoalOut] = None
    goal_year: int
    grimmory_admin_configured: bool
    spice_labels: list[str]
    spice_level: int
    # Whether a Grimmory refresh token is stored - never the token itself.
    has_grimmory_session: bool
    # Persisted shelf ids only - GET /api/settings/shelves does the live shelf-list fetch.
    want_to_read_shelf_id: Optional[int] = None
    sync_to_device_enabled: bool = False
    sync_to_device_shelf_id: Optional[int] = None
    pace_window: str
    pace: Optional[PaceOut] = None


class SyncResultOut(BaseModel):
    error: Optional[str] = None


class ShelfOptionOut(BaseModel):
    id: int
    name: str


class ShelfOptionsOut(BaseModel):
    shelves: list[ShelfOptionOut]
    # "reconnect_needed" | not-configured | a GrimmoryError message - always 200, never raised.
    error: Optional[str] = None


class ShelfSyncSettingsOut(BaseModel):
    want_to_read_shelf_id: Optional[int] = None
    sync_to_device_enabled: bool = False
    sync_to_device_shelf_id: Optional[int] = None


class SpiceResultOut(BaseModel):
    spice_level: int
    error: Optional[str] = None


class AdminEntryOut(BaseModel):
    # Set for owned_entries only when the row came from a manual match (drives Unmatch).
    id: Optional[int] = None
    title: str
    author: Optional[str] = None
    cover_url: Optional[str] = None
    wanted_by: list[str]
    # needed_entries only: the earliest predicted start among the readers who want it.
    needed_by: Optional[date] = None
    # Grimmory's own catalog id - unset for needed_entries (no match yet).
    grimmory_id: Optional[int] = None
    manually_matched: bool = False
    # Set only on an audiobook_entries row that's been paired to an ebook - see AdminPairAudiobookIn.
    paired_ebook_title: Optional[str] = None


class AdminOut(BaseModel):
    needed_entries: list[AdminEntryOut]
    owned_entries: list[AdminEntryOut]
    # In-library audiobooks, split out from owned_entries (see library_check.AUDIOBOOKS_ENABLED).
    audiobook_entries: list[AdminEntryOut]
    library_check_enabled: bool
    last_synced_at: Optional[str] = None
    last_error: Optional[str] = None


class ServiceAccountOut(BaseModel):
    username: Optional[str] = None
    password_set: bool


class AdminSettingsOut(BaseModel):
    service_account: Optional[ServiceAccountOut] = None
    sync_interval_minutes: int
    hardcover_api_key_set: bool
    default_sync_interval_minutes: int


# --- request bodies ---
# JSON bodies for the /api/* routes. A blank/omitted secret field (password, API key) means
# "leave it unchanged".


class LoginIn(BaseModel):
    username: str
    password: str


class OnboardingIn(BaseModel):
    target_count: Optional[int] = None
    year: Optional[int] = None


class GoalIn(BaseModel):
    target_count: int = Field(gt=0)
    year: int


class SyncIn(BaseModel):
    password: str = ""


class SpiceIn(BaseModel):
    level: int


class AdminPairAudiobookIn(BaseModel):
    ebook_grimmory_id: Optional[int] = None


class AdminMatchIn(BaseModel):
    # A Grimmory catalog id to pin this book to, or None to clear an existing manual match.
    grimmory_id: Optional[int] = None


class ShelfSyncSettingsIn(BaseModel):
    want_to_read_shelf_id: Optional[int] = None
    sync_to_device_enabled: bool = False
    sync_to_device_shelf_id: Optional[int] = None


class TBRCreateIn(BaseModel):
    title: str
    author: str = ""
    isbn: str = ""
    cover_url: str = ""
    published_date: str = ""
    grimmory_id: str = ""


class TBRDatesIn(BaseModel):
    started_at: str = ""
    finished_at: str = ""


class TBRPhysicalIn(BaseModel):
    owns_physical: bool


class TBRPhysicalPageCountIn(BaseModel):
    # None clears it - unlike the secret-settings "blank means unchanged" convention elsewhere,
    # this field has no other way to signal "I know it and it's actually unset" vs "leave it alone",
    # so this endpoint always overwrites with whatever's sent, no leave-unchanged semantics.
    physical_page_count: Optional[int] = Field(None, gt=0)


class PhysicalReadingSessionIn(BaseModel):
    start_time: str
    end_time: str
    start_page: int
    end_page: int

    @model_validator(mode="after")
    def _check_order(self) -> "PhysicalReadingSessionIn":
        start, end = dates.parse_instant(self.start_time), dates.parse_instant(self.end_time)
        if start is None or end is None:
            raise ValueError("Start and end times must be valid times")
        if end <= start:
            raise ValueError("End time must be after the start time")
        if self.start_page < 0:
            raise ValueError("Start page can't be negative")
        if self.end_page <= self.start_page:
            raise ValueError("End page must be after the start page")
        return self


class ReorderIn(BaseModel):
    """Entry ids for the "wanted" shelf in the desired order (first = top of the shelf) — see
    models.py:set_wanted_order, which scopes the update to the caller's own wanted entries only."""

    entry_ids: list[int]


class ViewPreferenceIn(BaseModel):
    view: Literal["spine", "cover"]


class CalendarViewPreferenceIn(BaseModel):
    view: Literal["grid", "list"]


class ServiceAccountIn(BaseModel):
    username: str = ""
    password: str = ""
    sync_interval_minutes: int = Field(60, gt=0)


class HardcoverSettingsIn(BaseModel):
    hardcover_api_key: str = ""
