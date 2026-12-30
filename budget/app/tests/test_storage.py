import os
import sqlite3
from pathlib import Path

import pytest

from budget.storage import db


def test_migrations_are_numbered_without_gaps() -> None:
    versions = [v for v, _, _ in db.migrations()]
    assert versions == list(range(1, len(versions) + 1))


def test_connect_migrates_and_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "ledger.db"
    conn = db.connect(path)
    latest = len(db.migrations())
    assert db.schema_version(conn) == latest
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"account", "account_alias", "txn", "txn_ref", "csv_row", "import_batch"} <= tables
    conn.close()
    conn = db.connect(path)  # drugi raz: nic do zrobienia
    assert db.migrate(conn) == latest


def test_foreign_keys_enforced() -> None:
    conn = db.connect(":memory:")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO account_alias (source, value, account_id) VALUES ('eb_uid', 'x', 999)"
        )


def test_newer_database_is_refused() -> None:
    conn = db.connect(":memory:")
    conn.execute("PRAGMA user_version = 999")
    with pytest.raises(db.MigrationError):
        db.migrate(conn)


def test_failed_migration_rolls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    bad = [(1, "001_bad.sql", "CREATE TABLE a (x INTEGER);\nCREATE TABLE a (x INTEGER);\n")]
    monkeypatch.setattr(db, "migrations", lambda: bad)
    with pytest.raises(db.MigrationError):
        db.migrate(conn)
    assert db.schema_version(conn) == 0
    assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0


def test_database_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "ledger.db"
    db.connect(path).close()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_wal_files_inherit_private_mode(tmp_path: Path) -> None:
    path = tmp_path / "ledger.db"
    conn = db.connect(path)
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (1)")
    wal = tmp_path / "ledger.db-wal"
    assert wal.exists() and wal.stat().st_mode & 0o777 == 0o600


def test_temp_files_in_memory(tmp_path: Path) -> None:
    """AppArmor add-onu nie pozwala pisać do /var/tmp, gdzie SQLite trzyma pliki tymczasowe."""
    conn = db.connect(tmp_path / "ledger.db")
    assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY


def test_learned_source_migration_keeps_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    every = db.migrations()
    monkeypatch.setattr(db, "migrations", lambda: every[:11])
    db.migrate(conn)
    conn.execute(
        "INSERT INTO account (id, kind, currency, created_at) VALUES (1, 'card', 'PLN', 'x')"
    )
    for i, source in enumerate(("manual", "rule", None)):
        conn.execute(
            "INSERT INTO txn (account_id, status, booking_date, amount, currency, description, "
            "kind, kind_source, fingerprint, source, first_seen_at, updated_at, category_id, "
            "category_source) VALUES (1, 'BOOK', '2026-09-01', '-1.00', 'PLN', '', 'card', "
            "'csv', ?, 'eb', 'x', 'x', 10, ?)",
            (f"fp{i}", source),
        )
    monkeypatch.setattr(db, "migrations", lambda: every)
    assert db.migrate(conn) == len(every)
    rows = conn.execute("SELECT category_id, category_source FROM txn ORDER BY id").fetchall()
    assert rows == [(10, "manual"), (10, "rule"), (10, None)]
    conn.execute("UPDATE txn SET category_source = 'learned' WHERE id = 3")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE txn SET category_source = 'other' WHERE id = 3")


def test_interest_migration_reclassifies_and_resets_manual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    every = db.migrations()
    monkeypatch.setattr(db, "migrations", lambda: every[:29])
    db.migrate(conn)
    conn.execute(
        "INSERT INTO account (id, kind, currency, created_at) VALUES (1, 'current', 'PLN', 'x')"
    )
    rows = [
        ("Odsetki - Kapitalizacja odsetek", "transfer_in", "heuristic", "manual", 102),
        ("Podatek od odsetek", "transfer_out", "heuristic", "rule", 102),
        ("Zwykly przelew", "transfer_in", "heuristic", "manual", 102),
        ("Kapitalizacja odsetek", "transfer_in", "manual", "manual", 102),
    ]
    for i, (desc, kind, ksrc, csrc, cat_id) in enumerate(rows):
        conn.execute(
            "INSERT INTO txn (account_id, status, booking_date, amount, currency, description, "
            "kind, kind_source, fingerprint, source, first_seen_at, updated_at, category_id, "
            "category_source) VALUES (1, 'BOOK', '2026-10-31', '1.00', 'PLN', ?, ?, ?, ?, 'eb', "
            "'x', 'x', ?, ?)",
            (desc, kind, ksrc, f"fp{i}", cat_id, csrc),
        )
    monkeypatch.setattr(db, "migrations", lambda: every)
    assert db.migrate(conn) >= 30
    got = conn.execute("SELECT kind, category_id, category_source FROM txn ORDER BY id").fetchall()
    assert got[0] == ("interest", None, None)
    assert got[1] == ("interest", 102, "rule")  # nie-ręczne przelicza silnik
    assert got[2] == ("transfer_in", 102, "manual")
    assert got[3] == ("transfer_in", 102, "manual")  # kind ręczny nietknięty
    assert conn.execute("SELECT slug FROM category WHERE id = 103").fetchone() == ("odsetki",)


def _fake_migrations(n: int) -> list[tuple[int, str, str]]:
    return [(v, f"{v:03}_t.sql", f"CREATE TABLE t{v} (x INTEGER);\n") for v in range(1, n + 1)]


def test_backup_before_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Przed migracją istniejącej bazy powstaje spójna kopia; zostają 3 ostatnie."""
    path = tmp_path / "budget.db"
    for n in range(1, 6):
        monkeypatch.setattr(db, "migrations", lambda n=n: _fake_migrations(n))
        db.connect(path).close()
        db.connect(path).close()  # bez migracji: bez nowej kopii
    copies = sorted(p.name for p in tmp_path.glob("budget.db.pre-*"))
    assert copies == ["budget.db.pre-003", "budget.db.pre-004", "budget.db.pre-005"]
    copy = tmp_path / "budget.db.pre-005"
    assert copy.stat().st_mode & 0o777 == 0o600
    old = sqlite3.connect(copy)
    assert old.execute("PRAGMA user_version").fetchone()[0] == 4
    tables = {r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "t4" in tables and "t5" not in tables
    old.close()


def test_failed_backup_stops_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "budget.db"
    monkeypatch.setattr(db, "migrations", lambda: _fake_migrations(1))
    db.connect(path).close()
    (tmp_path / "budget.db.pre-002.tmp").mkdir()  # kopii nie da się zapisać
    monkeypatch.setattr(db, "migrations", lambda: _fake_migrations(2))
    with pytest.raises(db.MigrationError):
        db.connect(path)
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    conn.close()


def test_leftover_tmp_copy_does_not_block_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ucięta kopia po przerwanym starcie nie może zatrzymać następnej migracji."""
    path = tmp_path / "budget.db"
    monkeypatch.setattr(db, "migrations", lambda: _fake_migrations(1))
    db.connect(path).close()
    (tmp_path / "budget.db.pre-002.tmp").write_bytes(b"ucieta kopia" * 100)
    monkeypatch.setattr(db, "migrations", lambda: _fake_migrations(2))
    db.connect(path).close()
    assert (tmp_path / "budget.db.pre-002").exists()


def test_backup_survives_higher_numbered_leftovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Po przywróceniu starszej bazy kopie o wyższych numerach nie wypierają świeżej."""
    path = tmp_path / "budget.db"
    monkeypatch.setattr(db, "migrations", lambda: _fake_migrations(1))
    db.connect(path).close()
    for n in (40, 41, 42):
        old = tmp_path / f"budget.db.pre-{n:03}"
        old.write_bytes(b"x")
        os.utime(old, (n, n))
    monkeypatch.setattr(db, "migrations", lambda: _fake_migrations(2))
    db.connect(path).close()
    copies = sorted(p.name for p in tmp_path.glob("budget.db.pre-*"))
    assert copies == ["budget.db.pre-002", "budget.db.pre-041", "budget.db.pre-042"]


def test_failed_backup_leaves_no_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "budget.db"
    monkeypatch.setattr(db, "migrations", lambda: _fake_migrations(1))
    db.connect(path).close()
    (tmp_path / "budget.db.pre-002").mkdir()  # podmiana na gotową kopię się nie uda
    monkeypatch.setattr(db, "migrations", lambda: _fake_migrations(2))
    with pytest.raises(db.MigrationError):
        db.connect(path)
    assert not (tmp_path / "budget.db.pre-002.tmp").exists()


def test_migration_error_survives_auto_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    """SQLite po części błędów sam wycofuje transakcję — przyczyna nie może zginąć."""
    conn = sqlite3.connect(":memory:", isolation_level=None)
    bad = [
        (
            1,
            "001_bad.sql",
            "CREATE TABLE a (x UNIQUE);\nINSERT INTO a VALUES (1);\n"
            "INSERT OR ROLLBACK INTO a VALUES (1);\n",
        )
    ]
    monkeypatch.setattr(db, "migrations", lambda: bad)
    with pytest.raises(db.MigrationError, match="001_bad"):
        db.migrate(conn)
