import pytest

from app import library_check, migrations, models
from app.sources.grimmory.adapter import merge_fragments


def _s(id, start, end, seconds, delta=None, book_type="AUDIOBOOK"):
    return {"id": id, "bookType": book_type, "startTime": start, "endTime": end,
            "durationSeconds": seconds, "endProgress": None, "progressDelta": delta}


def test_increment_fragments_merge_into_the_latest_ending_one_with_time_summed():
    merged = merge_fragments([
        _s(1, "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", 300),
        _s(2, "2026-01-01T10:00:00Z", "2026-01-01T10:20:00Z", 600),
        _s(3, "2026-01-01T10:00:00Z", "2026-01-01T10:10:00Z", 300),
    ])

    assert len(merged) == 1
    assert merged[0]["id"] == 2
    assert merged[0]["durationSeconds"] == 1200
    assert merged[0]["progressDelta"] is None


def test_checkpoint_fragments_count_once():
    # Each row counts from the start (300, 300, then the whole 15 minutes): summing them would
    # give 25 minutes for a 15-minute stretch.
    merged = merge_fragments([
        _s(1, "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", 300),
        _s(2, "2026-01-01T10:00:00Z", "2026-01-01T10:10:00Z", 300),
        _s(3, "2026-01-01T10:00:00Z", "2026-01-01T10:15:00Z", 900),
    ])

    assert [(s["id"], s["durationSeconds"]) for s in merged] == [(3, 900)]


def test_progress_deltas_are_summed_and_other_sessions_left_alone():
    merged = merge_fragments([
        _s(1, "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", 300, 2.0, "EBOOK"),
        _s(2, "2026-01-01T10:00:00Z", "2026-01-01T10:10:00Z", 300, 3.0, "EBOOK"),
        _s(3, "2026-01-02T10:00:00Z", "2026-01-02T10:10:00Z", 600, 4.0, "EBOOK"),
    ])

    assert [(s["id"], s["progressDelta"]) for s in merged] == [(2, 5.0), (3, 4.0)]


def test_never_merges_across_editions():
    merged = merge_fragments([
        _s(1, "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", 300, book_type="EBOOK"),
        _s(2, "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", 300, book_type="AUDIOBOOK"),
    ])

    assert len(merged) == 2


@pytest.fixture
def conn():
    connection = models.get_connection(":memory:")
    migrations.migrate(connection)
    yield connection
    connection.close()


def _entry(conn):
    user = models.get_or_create_user(conn, "Alice")
    book = models.create_book(conn, title="Dune")
    return models.add_tbr_entry(conn, user.id, book.id, status="reading")


def test_a_stretch_still_in_progress_re_merges_when_new_fragments_arrive(conn):
    entry = _entry(conn)
    models.add_cached_reading_sessions(conn, entry.id, "AUDIOBOOK", [_s(1, "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", 300)])
    assert library_check.stored_reading_sessions(conn, entry.id, "AUDIOBOOK")[0]["durationSeconds"] == 300

    models.add_cached_reading_sessions(conn, entry.id, "AUDIOBOOK", [_s(2, "2026-01-01T10:00:00Z", "2026-01-01T10:15:00Z", 600)])

    stored = library_check.stored_reading_sessions(conn, entry.id, "AUDIOBOOK")
    assert [(s["id"], s["durationSeconds"]) for s in stored] == [(2, 900)]
    assert conn.execute("SELECT COUNT(*) FROM reading_sessions").fetchone()[0] == 2  # nothing edited


def test_hiding_a_merged_session_hides_all_its_fragments(conn):
    entry = _entry(conn)
    models.add_cached_reading_sessions(conn, entry.id, "AUDIOBOOK", [
        _s(1, "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", 300),
        _s(2, "2026-01-01T10:00:00Z", "2026-01-01T10:15:00Z", 600),
    ])

    models.soft_delete_cached_reading_session(conn, entry.id, 2, "AUDIOBOOK")

    assert library_check.stored_reading_sessions(conn, entry.id, "AUDIOBOOK") == []


def test_a_live_fetch_still_leaves_out_hidden_sessions(conn, monkeypatch):
    entry = _entry(conn)
    session = _s(1, "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", 300, 5.0, "EBOOK")
    models.add_cached_reading_sessions(conn, entry.id, "EBOOK", [session])
    models.soft_delete_cached_reading_session(conn, entry.id, 1, "EBOOK")
    monkeypatch.setattr(library_check, "fetch_reading_sessions_for_book", lambda *a: [session])

    sessions = library_check.get_or_fetch_reading_sessions(conn, entry.id, "reading", "EBOOK", "https://g", "t", 9)

    assert sessions == []


def test_read_statuses_map_to_booknook_statuses():
    from app.sources.grimmory.adapter import target_status
    assert [target_status({"readStatus": s}) for s in ("READ", "RE_READING", "ABANDONED", "WONT_READ", "PAUSED", None)] == [
        "finished", "reading", "abandoned", "abandoned", None, None,
    ]


def test_finished_at_prefers_grimmorys_date_over_first_seen():
    from app.sources.grimmory.adapter import finished_at
    assert finished_at({"dateFinished": "2026-03-01T00:00:00Z"}, "2026-03-05T00:00:00Z") == "2026-03-01T00:00:00Z"
    assert finished_at({}, "2026-03-05T00:00:00Z") == "2026-03-05T00:00:00Z"


def test_recompute_stores_the_ledger(conn):
    user = models.get_or_create_user(conn, "Alice")
    book = models.create_book(conn, title="Dune")
    models.set_book_page_count(conn, book.id, 200)
    models.set_book_grimmory_id(conn, book.id, 42)
    entry = models.add_tbr_entry(conn, user.id, book.id, status="reading")
    models.add_cached_reading_sessions(conn, entry.id, "EBOOK", [
        {"id": 1, "startTime": "2026-03-01T10:00:00Z", "endProgress": 10.0, "progressDelta": 10.0, "durationSeconds": 600},
    ])

    library_check.recompute_entry(conn, entry.id)

    rows = models.list_daily_reading(conn, user.id)
    assert [(r["day"], r["pages"], r["seconds"]) for r in rows] == [("2026-03-01", 20.0, 600)]
