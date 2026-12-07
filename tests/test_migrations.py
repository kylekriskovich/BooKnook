import os

import pytest

from app import migrations, models


def _backups(tmp_path):
    folder = tmp_path / "backups"
    return sorted(os.listdir(folder)) if folder.exists() else []


def test_fresh_database_migrates_to_latest_without_backup(tmp_path):
    conn = models.get_connection(str(tmp_path / "tbr.db"))
    migrations.migrate(conn)

    assert migrations.schema_version(conn) == migrations.LATEST_VERSION
    assert _backups(tmp_path) == []  # nothing worth backing up yet
    conn.close()


def test_unversioned_database_is_backed_up_then_upgraded(tmp_path):
    conn = models.get_connection(str(tmp_path / "tbr.db"))
    migrations._m001_baseline(conn)  # a pre-versioning database: tables present, user_version 0
    conn.commit()
    user_id = conn.execute("INSERT INTO users (name) VALUES ('Alice')").lastrowid
    conn.commit()

    migrations.migrate(conn)

    assert migrations.schema_version(conn) == migrations.LATEST_VERSION
    assert models.get_user(conn, user_id).name == "Alice"
    [backup] = _backups(tmp_path)
    assert backup.endswith("-v0-auto.db")
    conn.close()


def test_migrate_is_a_no_op_when_up_to_date(tmp_path):
    conn = models.get_connection(str(tmp_path / "tbr.db"))
    migrations._m001_baseline(conn)
    conn.commit()
    migrations.migrate(conn)
    migrations.migrate(conn)

    assert len(_backups(tmp_path)) == 1
    conn.close()


def test_database_newer_than_code_is_refused(tmp_path):
    conn = models.get_connection(str(tmp_path / "tbr.db"))
    conn.execute(f"PRAGMA user_version = {migrations.LATEST_VERSION + 1}")

    with pytest.raises(RuntimeError, match="newer build"):
        migrations.migrate(conn)
    conn.close()


def test_auto_backups_are_pruned_but_manual_ones_kept(tmp_path):
    conn = models.get_connection(str(tmp_path / "tbr.db"))
    migrations.migrate(conn)
    manual = migrations.backup_database(conn, label="manual")
    for _ in range(migrations.AUTO_BACKUPS_KEPT + 2):
        migrations.backup_database(conn, label="auto")

    names = _backups(tmp_path)
    assert sum(n.endswith("-auto.db") for n in names) == migrations.AUTO_BACKUPS_KEPT
    assert os.path.basename(manual) in names
    conn.close()


def test_in_memory_database_skips_backup():
    conn = models.get_connection(":memory:")
    migrations.migrate(conn)

    assert migrations.backup_database(conn) is None
    conn.close()


def test_goals_migration_keys_existing_goals_by_the_year_they_were_set(tmp_path):
    conn = models.get_connection(str(tmp_path / "tbr.db"))
    migrations._m001_baseline(conn)
    conn.execute("PRAGMA user_version = 1")
    alice = conn.execute("INSERT INTO users (name) VALUES ('Alice')").lastrowid
    bob = conn.execute("INSERT INTO users (name) VALUES ('Bob')").lastrowid
    conn.commit()
    conn.execute(
        "INSERT INTO goals (user_id, timeframe, target_count, created_at) VALUES "
        "(?, 'year', 50, '2026-08-10 04:47:48'), (?, 'year', 20, '2025-12-30 10:00:00')",
        (alice, bob),
    )
    conn.commit()

    migrations.migrate(conn)

    assert models.get_goal(conn, alice, 2026).target_count == 50
    assert models.get_goal(conn, bob, 2025).target_count == 20
    models.upsert_goal(conn, alice, 2027, 60)
    assert models.get_goal(conn, alice, 2026).target_count == 50  # 2026 kept
    conn.close()


def _database_at_version_2(tmp_path):
    conn = models.get_connection(str(tmp_path / "tbr.db"))
    migrations._m001_baseline(conn)
    migrations._m002_goals_per_year(conn)
    conn.execute("PRAGMA user_version = 2")
    return conn


def test_settings_migration_keeps_the_admin_account_as_the_service_account(tmp_path):
    conn = _database_at_version_2(tmp_path)
    conn.execute("INSERT INTO library_settings (id, base_url, username, password, sync_interval_minutes) "
                 "VALUES (1, 'https://g.example.com', 'sync', 'sync-pw', 30)")
    conn.execute("INSERT INTO grimmory_admin_settings (id, username, password) VALUES (1, 'admin', 'admin-pw')")
    conn.execute("INSERT INTO search_settings (id, hardcover_api_key) VALUES (1, 'hc-key')")
    conn.execute("INSERT INTO library_sync_state (id, last_synced_at, last_error) VALUES (1, '2026-12-07T06:48:50Z', NULL)")
    conn.commit()

    migrations.migrate(conn)

    assert models.get_service_account(conn) == models.ServiceAccount("admin", "admin-pw")
    assert models.get_sync_interval_minutes(conn) == 30
    assert models.get_hardcover_api_key(conn) == "hc-key"
    assert models.get_library_sync_state(conn).last_synced_at == "2026-12-07T06:48:50Z"
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not tables & {"library_settings", "grimmory_admin_settings", "search_settings", "library_sync_state"}
    conn.close()


def test_settings_migration_falls_back_to_the_sync_account_without_an_admin_one(tmp_path):
    conn = _database_at_version_2(tmp_path)
    conn.execute("INSERT INTO library_settings (id, base_url, username, password, sync_interval_minutes) "
                 "VALUES (1, NULL, 'sync', 'sync-pw', 60)")
    conn.commit()

    migrations.migrate(conn)

    assert models.get_service_account(conn) == models.ServiceAccount("sync", "sync-pw")
    assert models.get_hardcover_api_key(conn) is None
    conn.close()


def test_settings_migration_on_an_unconfigured_database_leaves_settings_empty(tmp_path):
    conn = _database_at_version_2(tmp_path)
    conn.commit()

    migrations.migrate(conn)

    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0
    conn.close()


def test_sessions_migration_merges_both_tables_and_keeps_hidden_rows(tmp_path):
    conn = _database_at_version_2(tmp_path)
    migrations._m003_settings_and_one_service_account(conn)
    conn.execute("INSERT INTO users (id, name) VALUES (1, 'Alice')")
    conn.execute("INSERT INTO books (id, title) VALUES (1, 'Dune')")
    conn.execute("INSERT INTO tbr_entries (id, user_id, book_id, status) VALUES (1, 1, 1, 'reading')")
    conn.execute(
        "INSERT INTO physical_reading_sessions (id, entry_id, start_time, end_time, start_page, end_page)"
        " VALUES (7, 1, '2026-01-02T10:00:00Z', '2026-01-02T11:00:00Z', 10, 40)"
    )
    conn.executemany(
        "INSERT INTO cached_reading_sessions (entry_id, grimmory_session_id, book_type, start_time,"
        " duration_seconds, progress_delta, deleted_at) VALUES (1, ?, ?, ?, 600, 5.0, ?)",
        [(100, "EBOOK", "2026-01-01T10:00:00Z", None), (100, "AUDIOBOOK", "2026-01-03T10:00:00Z", "2026-02-01")],
    )

    migrations._m004_one_reading_sessions_table(conn)

    rows = conn.execute(
        "SELECT id, source, grimmory_session_id, start_page, end_page, progress_delta, deleted_at"
        " FROM reading_sessions ORDER BY start_time"
    ).fetchall()
    assert [tuple(r)[1:] for r in rows] == [
        ("ebook", 100, None, None, 5.0, None),
        ("physical", None, 10, 40, None, None),
        ("audiobook", 100, None, None, 5.0, "2026-02-01"),
    ]
    assert rows[1][0] == 7  # physical ids survive; the session log exposes them
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not tables & {"cached_reading_sessions", "physical_reading_sessions"}


def _database_at_version_4(tmp_path):
    conn = _database_at_version_2(tmp_path)
    migrations._m003_settings_and_one_service_account(conn)
    migrations._m004_one_reading_sessions_table(conn)
    conn.execute("PRAGMA user_version = 4")
    return conn


def test_editions_migration_merges_duplicate_books_and_keeps_every_pairing(tmp_path):
    conn = _database_at_version_4(tmp_path)
    conn.executemany("INSERT INTO users (id, name) VALUES (?, ?)", [(1, "Alice"), (2, "Bob")])
    conn.executemany(
        "INSERT INTO books (id, title, isbn, grimmory_book_id, format, cover_url) VALUES (?, ?, ?, ?, ?, ?)",
        [(1, "Dune", None, 10, "EPUB", None),            # orphan copy
         (2, "Dune", "9780441172719", 10, "EPUB", "/covers/2.jpg"),
         (3, "Dune", None, 10, "EPUB", None)],           # another reader's copy
    )
    conn.executemany(
        "INSERT INTO tbr_entries (id, user_id, book_id, status) VALUES (?, ?, ?, 'reading')", [(1, 1, 2), (2, 2, 3)]
    )
    conn.execute(
        "INSERT INTO library_catalog (title, authors, grimmory_id, format) VALUES ('Mistborn', '[\"Brandon Sanderson\"]', 20, 'EPUB')"
    )
    conn.executemany("INSERT INTO audiobook_pairings VALUES (?, ?)", [(11, 10), (21, 20)])
    conn.executemany("INSERT INTO linked_editions VALUES (?, ?, 'AUDIOBOOK')", [(11, 10), (21, 20)])

    migrations._m005_editions(conn)

    assert [tuple(r) for r in conn.execute("SELECT id, book_id FROM tbr_entries ORDER BY id")] == [(1, 2), (2, 2)]
    books = {r["id"]: r for r in conn.execute("SELECT * FROM books")}
    assert set(books) == {2, 4}  # the Dune copies merged; Mistborn made for its pairing
    assert books[4]["author"] == "Brandon Sanderson"
    assert "grimmory_book_id" not in books[2].keys()
    assert models.get_audiobook_pairings(conn) == {11: 10, 21: 20}
    assert models.get_book(conn, 2).grimmory_book_id == 10


def test_editions_migration_moves_sessions_when_one_reader_had_both_copies(tmp_path):
    conn = _database_at_version_4(tmp_path)
    conn.execute("INSERT INTO users (id, name) VALUES (1, 'Alice')")
    conn.executemany("INSERT INTO books (id, title, grimmory_book_id) VALUES (?, 'Dune', 10)", [(1,), (2,)])
    conn.executemany("INSERT INTO tbr_entries (id, user_id, book_id) VALUES (?, 1, ?)", [(1, 1), (2, 2)])
    conn.execute(
        "INSERT INTO reading_sessions (entry_id, source, start_time, start_page, end_page)"
        " VALUES (2, 'physical', '2026-01-01T10:00:00Z', 0, 20)"
    )

    migrations._m005_editions(conn)

    assert [tuple(r) for r in conn.execute("SELECT id, book_id FROM tbr_entries")] == [(1, 1)]
    assert [r[0] for r in conn.execute("SELECT entry_id FROM reading_sessions")] == [1]


def test_migration_8_drops_audiobook_snapshots(tmp_path):
    conn = _database_at_version_4(tmp_path)
    for step in (migrations._m005_editions, migrations._m006_reading_ledger, migrations._m007_pace_window):
        step(conn)

    migrations._m008_drop_audiobook_snapshots(conn)

    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "audiobook_progress_snapshots" not in tables


def test_migration_9_adds_edition_columns_to_daily_reading(tmp_path):
    conn = _database_at_version_4(tmp_path)
    for step in (migrations._m005_editions, migrations._m006_reading_ledger, migrations._m007_pace_window,
                 migrations._m008_drop_audiobook_snapshots):
        step(conn)

    migrations._m009_daily_reading_by_edition(conn)

    columns = {r[1] for r in conn.execute("PRAGMA table_info(daily_reading)")}
    assert {"ebook_pages", "ebook_seconds", "audiobook_pages", "audiobook_seconds",
            "physical_pages", "physical_seconds"} <= columns
