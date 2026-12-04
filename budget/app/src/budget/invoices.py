"""Magazyn faktur (M37 E3): odczyt plików ze źródeł i zapis metadanych do bazy.

Każde źródło (np. add-on albo skrypt dostawcy) zapisuje `/share/faktury/<źródło>/faktury.json`,
a obok PDF-y. Budżet czyta je tylko do odczytu; w tabeli `invoice` trzyma metadane i historię,
więc faktura, która zniknęła z pliku, zostaje.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from budget import money
from budget.storage import db

log = logging.getLogger(__name__)

FILE_NAME = "faktury.json"
STATUSES = ("oplacona", "nieoplacona", "czesciowo", "w_toku")
_SOURCE_RE = re.compile(r"[a-z0-9_-]+")
_PDF_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*\.pdf")


@dataclass(frozen=True)
class Invoice:
    source: str  # nazwa katalogu źródła
    number: str
    issued_on: str | None  # daty ISO
    due_on: str | None
    amount: Decimal  # kwota przelewu
    due_amount: Decimal  # do zapłaty
    gross: Decimal | None  # kwota z faktury, gdy różni się od przelewu
    status: str
    period_from: str | None
    period_to: str | None
    pdf: str | None  # nazwa pliku w katalogu źródła


@dataclass(frozen=True)
class StoreResult:
    added: int
    updated: int


def _amount(value: Any) -> Decimal | None:
    try:
        return money.parse(str(value)) if value is not None else None
    except money.AmountError:
        return None


def _date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _pdf_name(value: Any) -> str | None:
    return value if isinstance(value, str) and _PDF_RE.fullmatch(value) else None


def _invoice(source: str, item: Any) -> Invoice | None:
    if not isinstance(item, dict):
        return None
    number, status = item.get("numer"), item.get("status")
    amount, due_amount = _amount(item.get("kwota")), _amount(item.get("do_zaplaty"))
    if not isinstance(number, str) or not number.strip() or status not in STATUSES:
        return None
    if amount is None or due_amount is None:
        return None
    return Invoice(
        source=source,
        number=number,
        issued_on=_date(item.get("data_wystawienia")),
        due_on=_date(item.get("termin_platnosci")),
        amount=amount,
        due_amount=due_amount,
        gross=_amount(item.get("brutto")),
        status=status,
        period_from=_date(item.get("okres_od")),
        period_to=_date(item.get("okres_do")),
        pdf=_pdf_name(item.get("pdf")),
    )


def _load_source(directory: Path) -> list[Invoice]:
    path = directory / FILE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RecursionError) as exc:
        log.warning("Faktury: nieczytelny %s (%s)", path, type(exc).__name__)
        return []
    items = data.get("faktury") if isinstance(data, dict) else None
    if not isinstance(items, list):
        log.warning("Faktury: zły kształt %s (brak listy `faktury`)", path)
        return []
    parsed = [_invoice(directory.name, item) for item in items]
    out = [i for i in parsed if i is not None]
    if skipped := len(parsed) - len(out):
        log.warning("Faktury (%s): pominięte wadliwe pozycje: %d", directory.name, skipped)
    return out


def load(root: Path) -> list[Invoice]:
    """Faktury ze wszystkich źródeł; brak katalogu albo pliku = nic, złe źródło pomijane."""
    if not root.is_dir():
        return []
    return [
        invoice
        for directory in sorted(root.iterdir())
        if _SOURCE_RE.fullmatch(directory.name) and directory.is_dir()
        for invoice in _load_source(directory)
    ]


def _values(invoice: Invoice) -> dict[str, str | None]:
    """Pola faktury w zapisie bazy (kwoty jako kanoniczny tekst)."""
    return {k: money.fmt(v) if isinstance(v, Decimal) else v for k, v in asdict(invoice).items()}


def store(conn: sqlite3.Connection, invoices: list[Invoice]) -> StoreResult:
    """Dodaj albo zaktualizuj po (źródło, numer); nic nie kasuje. Transakcję otwiera wołający."""
    added = updated = 0
    for invoice in invoices:
        new = _values(invoice)
        old = conn.execute(
            "SELECT * FROM invoice WHERE source = ? AND number = ?",
            (invoice.source, invoice.number),
        ).fetchone()
        now = db.now_iso()
        if old is None:
            row = {**new, "first_seen": now, "updated_at": now}
            conn.execute(
                f"INSERT INTO invoice ({', '.join(row)}) "
                f"VALUES ({', '.join(f':{k}' for k in row)})",
                row,
            )
            added += 1
            continue
        new["pdf"] = new["pdf"] or old["pdf"]  # chwilowy brak PDF w eksporcie go nie gubi
        if all(old[k] == v for k, v in new.items()):
            continue
        row = {**new, "updated_at": now}
        conn.execute(
            f"UPDATE invoice SET {', '.join(f'{k} = :{k}' for k in row)} WHERE id = :id",
            {**row, "id": old["id"]},
        )
        updated += 1
    return StoreResult(added, updated)


def pdf_path(conn: sqlite3.Connection, root: Path, invoice_id: int) -> Path | None:
    """Plik PDF faktury; None, gdy go brak albo prowadzi poza katalog źródła (też symlinkiem)."""
    row = conn.execute("SELECT source, pdf FROM invoice WHERE id = ?", (invoice_id,)).fetchone()
    if row is None or _pdf_name(row["pdf"]) is None:
        return None
    try:
        directory = (root / str(row["source"])).resolve()
        path = (directory / str(row["pdf"])).resolve()
        if not path.is_relative_to(directory) or not path.is_file():
            return None
    except (OSError, RuntimeError):  # RuntimeError: pętla dowiązań
        return None
    return path
