import datetime as dt
from zoneinfo import ZoneInfo

from app.domain.ledger import build

UTC = ZoneInfo("UTC")
D = dt.date


def ebook(day, end, seconds=600, delta=None):
    return {"startTime": f"2026-03-{day:02d}T10:00:00Z", "endProgress": end, "durationSeconds": seconds,
            "progressDelta": delta}


def audio(day, seconds, hour=12):
    return {"startTime": f"2026-03-{day:02d}T{hour:02d}:00:00Z", "durationSeconds": seconds}


def physical(day, end=None, page_delta=None, seconds=1800, start=None):
    return {"startTime": f"2026-03-{day:02d}T20:00:00Z", "startProgress": start, "endProgress": end,
            "pageDelta": page_delta, "durationSeconds": seconds}


def pages(days):
    return {d.day: round(d.pages, 1) for d in days}


def test_ebook_progress_becomes_pages_per_day():
    days = build([ebook(1, 10.0), ebook(2, 25.0)], [], [], 200, zone=UTC)
    assert pages(days) == {D(2026, 3, 1): 20.0, D(2026, 3, 2): 30.0}


def test_rereading_covered_ground_on_another_edition_adds_no_pages():
    days = build([ebook(1, 40.0), ebook(3, 50.0)], [], [physical(2, end=30.0)], 100, zone=UTC)
    assert pages(days) == {D(2026, 3, 1): 40.0, D(2026, 3, 2): 0.0, D(2026, 3, 3): 10.0}
    assert days[1].seconds == 1800  # the time still counts


def test_physical_without_a_page_count_moves_forward_by_its_pages():
    days = build([ebook(1, 10.0)], [], [physical(2, page_delta=30)], 300, zone=UTC)
    assert pages(days) == {D(2026, 3, 1): 30.0, D(2026, 3, 2): 30.0}


def test_listening_shares_the_gap_to_the_next_known_position_by_minutes():
    # Ebook at 10%, then 10 and 30 minutes of listening and a 10-minute ebook session reaching 60%.
    days = build([ebook(1, 10.0), ebook(4, 60.0)], [audio(2, 600), audio(3, 1800)], [], 100, zone=UTC)
    assert pages(days) == {D(2026, 3, 1): 10.0, D(2026, 3, 2): 10.0, D(2026, 3, 3): 30.0, D(2026, 3, 4): 10.0}


def test_a_reading_session_after_listening_shares_by_minutes_not_its_own_delta():
    # The ebook's delta (40%) includes skipping ahead to where the listening got to.
    days = build([ebook(1, 10.0), ebook(3, 50.0, delta=40.0)], [audio(2, 600)], [], 100, zone=UTC)
    assert pages(days) == {D(2026, 3, 1): 10.0, D(2026, 3, 2): 20.0, D(2026, 3, 3): 20.0}


def test_listening_after_the_last_known_position_adds_time_only():
    days = build([ebook(1, 10.0)], [audio(2, 600)], [], 100, zone=UTC)
    assert [(d.day.day, d.pages, d.seconds) for d in days] == [(1, 10.0, 600), (2, 0.0, 600)]


def test_finished_audiobook_only_book_spreads_its_pages_by_minutes():
    days = build([audio(1, 1800), audio(2, 3600)], [], [], 300, main_is_audiobook=True,
                 end_position=("2026-03-03T00:00:00Z", 100.0), zone=UTC)
    assert pages(days) == {D(2026, 3, 1): 100.0, D(2026, 3, 2): 200.0}


def test_current_audiobook_percent_bounds_listening_in_progress():
    days = build([ebook(1, 20.0)], [audio(2, 600)], [], 100,
                 end_position=("2026-03-05T00:00:00Z", 35.0), zone=UTC)
    assert pages(days) == {D(2026, 3, 1): 20.0, D(2026, 3, 2): 15.0}


def test_finished_book_without_sessions_spreads_its_pages_over_the_span():
    days = build([], [], [], 100, span=(D(2026, 3, 1), D(2026, 3, 4)), span_percent=100.0, zone=UTC)
    assert pages(days) == {D(2026, 3, d): 25.0 for d in (1, 2, 3, 4)}
    assert all(d.estimated for d in days)


def test_progress_never_passes_the_end_of_the_book():
    days = build([ebook(1, 90.0), ebook(2, 130.0)], [], [], 100, zone=UTC)
    assert sum(d.pages for d in days) == 100.0


def test_unknown_length_keeps_time_but_no_pages():
    days = build([ebook(1, 50.0)], [], [], None, zone=UTC)
    assert [(d.pages, d.seconds) for d in days] == [(0.0, 600)]


def test_book_without_sessions_and_unknown_progress_still_marks_its_span_as_read():
    days = build([], [], [], 300, span=(D(2026, 3, 1), D(2026, 3, 3)), zone=UTC)
    assert [(d.day.day, d.pages, d.read) for d in days] == [(1, 0.0, True), (2, 0.0, True), (3, 0.0, True)]


def test_reading_book_without_sessions_spreads_its_known_progress():
    days = build([], [], [], 300, span=(D(2026, 3, 1), D(2026, 3, 3)), span_percent=30.0, zone=UTC)
    assert pages(days) == {D(2026, 3, d): 30.0 for d in (1, 2, 3)}


def test_sessions_with_pages_take_priority_over_the_span():
    days = build([ebook(2, 10.0)], [], [], 100, span=(D(2026, 3, 1), D(2026, 3, 3)), span_percent=100.0, zone=UTC)
    assert pages(days) == {D(2026, 3, 2): 10.0}


def test_sessions_without_a_known_length_keep_their_own_days():
    days = build([ebook(2, 10.0)], [], [], None, span=(D(2026, 3, 1), D(2026, 3, 9)), zone=UTC)
    assert [d.day.day for d in days] == [2]


def test_a_physical_session_keeps_its_typed_pages_and_listening_fills_before_it():
    days = build([ebook(1, 10.0)], [audio(2, 600)], [physical(3, start=30.0, end=40.0)], 100, zone=UTC)
    assert pages(days) == {D(2026, 3, 1): 10.0, D(2026, 3, 2): 20.0, D(2026, 3, 3): 10.0}
