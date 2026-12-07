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
    user = models.create_user(conn, "Alice")

    migrations.migrate(conn)

    assert migrations.schema_version(conn) == migrations.LATEST_VERSION
    assert models.get_user(conn, user.id).name == "Alice"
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
    alice = models.create_user(conn, "Alice")
    bob = models.create_user(conn, "Bob")
    conn.execute(
        "INSERT INTO goals (user_id, timeframe, target_count, created_at) VALUES "
        "(?, 'year', 50, '2026-08-10 04:47:48'), (?, 'year', 20, '2025-12-30 10:00:00')",
        (alice.id, bob.id),
    )
    conn.commit()

    migrations.migrate(conn)

    assert models.get_goal(conn, alice.id, 2026).target_count == 50
    assert models.get_goal(conn, bob.id, 2025).target_count == 20
    models.upsert_goal(conn, alice.id, 2027, 60)
    assert models.get_goal(conn, alice.id, 2026).target_count == 50  # 2026 kept
    conn.close()
