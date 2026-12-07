import datetime as dt
from zoneinfo import ZoneInfo

from app.domain.ledger import audiobook_positions, build

UTC = ZoneInfo("UTC")
D = dt.date


def ebook(day, end, seconds=600):
    return {"startTime": f"2026-03-{day:02d}T10:00:00Z", "endProgress": end, "durationSeconds": seconds}


def audio(day, seconds, hour=12):
    return {"startTime": f"2026-03-{day:02d}T{hour:02d}:00:00Z", "durationSeconds": seconds}


def physical(day, end=None, page_delta=None, seconds=1800):
    return {"startTime": f"2026-03-{day:02d}T20:00:00Z", "endProgress": end, "pageDelta": page_delta, "durationSeconds": seconds}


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


def test_audiobook_change_is_spread_by_minutes_listened():
    snapshots = [("2026-03-03T00:00:00Z", 30.0)]
    positioned = audiobook_positions([audio(1, 600), audio(2, 1200)], snapshots)
    assert [round(p, 1) for _, p in positioned] == [10.0, 30.0]


def test_listening_after_the_last_snapshot_has_no_position_yet():
    positioned = audiobook_positions([audio(1, 600), audio(5, 600)], [("2026-03-03T00:00:00Z", 20.0)])
    assert [p for _, p in positioned] == [20.0, None]


def test_paired_audiobook_and_ebook_share_one_progress_line():
    # Listened to 30% over days 1-2, then read the ebook from 30% to 50% on day 3.
    days = build(
        [ebook(3, 50.0)], [audio(1, 600), audio(2, 1200)], [], 100,
        audio_snapshots=[("2026-03-02T23:00:00Z", 30.0)], zone=UTC,
    )
    assert pages(days) == {D(2026, 3, 1): 10.0, D(2026, 3, 2): 20.0, D(2026, 3, 3): 20.0}


def test_audiobook_only_book_uses_its_own_sessions_as_main():
    days = build(
        [audio(1, 1800), audio(2, 1800)], [], [], 300, main_is_audiobook=True,
        audio_snapshots=[("2026-03-03T00:00:00Z", 100.0)], zone=UTC,
    )
    assert pages(days) == {D(2026, 3, 1): 150.0, D(2026, 3, 2): 150.0}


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
