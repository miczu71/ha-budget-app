"""Połączenie z bazą i migracje.

Migracje to pliki `migrations/NNN_nazwa.sql`; numer pliku = wersja schematu po jego
wykonaniu (`PRAGMA user_version`). Każda migracja w osobnej transakcji.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing, suppress
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any

from budget.normalize import fold

_MIGRATION_RE = re.compile(r"^(\d{3})_[\w-]+\.sql$")
KEEP_BACKUPS = 3


class MigrationError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def migrations() -> list[tuple[int, str, str]]:
    """(wersja, nazwa pliku, SQL) posortowane rosnąco."""
    out = []
    for entry in resources.files("budget.storage").joinpath("migrations").iterdir():
        if m := _MIGRATION_RE.match(entry.name):
            out.append((int(m.group(1)), entry.name, entry.read_text(encoding="utf-8")))
    out.sort()
    versions = [v for v, _, _ in out]
    if versions != list(range(1, len(versions) + 1)):
        raise MigrationError(f"luka albo duplikat w numeracji migracji: {versions}")
    return out


def schema_version(conn: sqlite3.Connection) -> int:
    version: int = conn.execute("PRAGMA user_version").fetchone()[0]
    return version


def migrate(conn: sqlite3.Connection) -> int:
    """Wykonaj brakujące migracje; zwraca wersję schematu."""
    current = schema_version(conn)
    available = migrations()
    if current > len(available):
        raise MigrationError(
            f"baza w wersji {current}, a add-on zna tylko {len(available)} — nowsza baza?"
        )
    for version, name, sql in available[current:]:
        try:
            conn.execute("BEGIN")
            # executescript zatwierdza otwartą transakcję, więc instrukcje idą pojedynczo
            for statement in _statements(sql):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version}")
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            if conn.in_transaction:  # część błędów SQLite sama wycofuje transakcję
                conn.execute("ROLLBACK")
            raise MigrationError(f"migracja {name} nie powiodła się: {exc}") from exc
    return schema_version(conn)


def _backup(conn: sqlite3.Connection, path: Path, version: int) -> None:
    """Spójna kopia `<baza>.pre-NNN` przed migracją NNN; zostaje KEEP_BACKUPS najnowszych."""
    target = path.with_name(f"{path.name}.pre-{version:03}")
    tmp = target.with_name(f"{target.name}.tmp")  # przerwana kopia nie udaje dobrej
    try:
        tmp.unlink(missing_ok=True)  # resztka po przerwanym starcie
        tmp.touch(mode=0o600)
        tmp.chmod(0o600)
        with closing(sqlite3.connect(tmp)) as copy:
            conn.backup(copy)
        tmp.replace(target)
    except (OSError, sqlite3.Error) as exc:
        with suppress(OSError):  # ucięta kopia nie zajmuje dysku; liczy się pierwszy błąd
            tmp.unlink()
        raise MigrationError(f"nie udała się kopia bazy przed migracją: {exc}") from exc
    # wg czasu, nie numeru: po przywróceniu starszej bazy wyższe numery są starsze
    others = [p for p in backups(path) if p != target]
    for old in others[: -(KEEP_BACKUPS - 1)]:
        old.unlink()


def backups(path: Path) -> list[Path]:
    """Kopie `<baza>.pre-NNN`, od najstarszej."""
    found = path.parent.glob(f"{path.name}.pre-[0-9][0-9][0-9]")
    return sorted(found, key=lambda p: (p.stat().st_mtime_ns, p.name))


def _statements(sql: str) -> list[str]:
    out, buf = [], ""
    for line in sql.splitlines(keepends=True):
        if line.lstrip().startswith("--"):
            continue
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        raise MigrationError("niedokończona instrukcja SQL na końcu migracji")
    return out


def connect(path: Path | str) -> sqlite3.Connection:
    """Połączenie z włączonymi kluczami obcymi i WAL; schemat zmigrowany."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Dane finansowe: plik tylko dla właściciela (SQLite nadaje -wal/-shm te same prawa)
        Path(path).touch(mode=0o600, exist_ok=True)
        Path(path).chmod(0o600)
    conn = sqlite3.connect(path, isolation_level=None)  # transakcje jawnie (BEGIN/COMMIT)
    conn.row_factory = sqlite3.Row
    # Wyszukiwanie w SQL tak samo jak reguły: bez ogonków i wielkości liter (budget.normalize)
    conn.create_function("fold", 1, fold, deterministic=True)
    conn.execute("PRAGMA foreign_keys = ON")
    # Pliki tymczasowe SQLite (np. UPDATE z podzapytaniem) w pamięci: bez SQLITE_TMPDIR SQLite
    # wybiera /var/tmp, a profil AppArmor add-onu pozwala pisać tylko do /data, /config i /tmp
    # („unable to open database file” na produkcji w 0.24.1).
    conn.execute("PRAGMA temp_store = MEMORY")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        current = schema_version(conn)
        if 0 < current < len(migrations()):  # nowej, pustej bazy nie ma co kopiować
            _backup(conn, Path(path), current + 1)
    migrate(conn)
    return conn


def kv_get(conn: sqlite3.Connection, key: str) -> Any:
    """Wartość z tabeli `kv` (JSON) albo None."""
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else None


def keep_ok_at(raw: dict[str, Any]) -> None:
    """Stan monitora sprzed `ok_at`: zanim nowy odczyt nadpisze `checked`, `checked` bez błędu
    zostaje zapamiętane jako ostatni udany odczyt."""
    if raw.get("checked") and not raw.get("error"):
        raw.setdefault("ok_at", raw["checked"])


def kv_set(conn: sqlite3.Connection, key: str, value: Any) -> None:
    """Zapis do `kv`; `None` usuwa klucz."""
    if value is None:
        conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        return
    conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, json.dumps(value, ensure_ascii=False, default=str), now_iso()),
    )
