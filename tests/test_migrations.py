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


def test_unversioned_database_is_backed_up_then_marked_v1(tmp_path):
    conn = models.get_connection(str(tmp_path / "tbr.db"))
    migrations._m001_baseline(conn)  # a pre-versioning database: tables present, user_version 0
    conn.commit()
    user = models.create_user(conn, "Alice")

    migrations.migrate(conn)

    assert migrations.schema_version(conn) == 1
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
