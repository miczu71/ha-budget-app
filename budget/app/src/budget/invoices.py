"""Magazyn faktur (M37 E3): odczyt plików ze źródeł i zapis metadanych do bazy.

Każde źródło (np. add-on albo skrypt dostawcy) zapisuje `/share/faktury/<źródło>/faktury.json`,
a obok PDF-y. Budżet czyta je tylko do odczytu; w tabeli `invoice` trzyma metadane i historię,
więc faktura, która zniknęła z pliku, zostaje (z datą zniknięcia w `missing_since`).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterable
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
FEEDS_KEY = "invoice_feeds"  # kv: źródło → data ostatniego odczytanego eksportu
_SOURCE_RE = re.compile(r"[a-z0-9_-]+")
_PDF_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*\.pdf")
_CURRENCY_RE = re.compile(r"[A-Za-z]{3}")


@dataclass(frozen=True)
class Item:
    """Pozycja faktury."""

    name: str
    amount: Decimal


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
    seller: str | None = None
    seller_nip: str | None = None
    currency: str = "PLN"  # "" = nieznana
    needs_review: bool = False
    items: tuple[Item, ...] = ()  # tabela `invoice_item`
    kind: str = "faktura"  # albo "korekta": `amount` = ile sprzedawca ma oddać
    corrects: str | None = None  # numer faktury pierwotnej


class Loaded(list[Invoice]):
    """Wynik `load`; `complete`: źródła, których plik wczytał się w całości; `exported`: daty
    z pola `wygenerowano`."""

    def __init__(
        self,
        invoices: Iterable[Invoice] = (),
        complete: Iterable[str] = (),
        exported: dict[str, str] | None = None,
    ) -> None:
        super().__init__(invoices)
        self.complete = frozenset(complete)
        self.exported = exported or {}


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


def _text(value: Any) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _currency(value: Any) -> str:
    """Trzy litery → kod waluty; cokolwiek innego → "" (nieznana, nie zgadujemy złotych)."""
    return value.upper() if isinstance(value, str) and _CURRENCY_RE.fullmatch(value) else ""


def _items(value: Any) -> tuple[Item, ...]:
    """Pozycje faktury; wadliwa (bez nazwy albo kwoty) jest pomijana."""
    if not isinstance(value, list):
        return ()
    found = ((_text(v.get("nazwa")), _amount(v.get("kwota"))) for v in value if isinstance(v, dict))
    items = tuple(Item(name, amount) for name, amount in found if name and amount is not None)
    if dropped := len(value) - len(items):
        log.warning("Faktury: pominięte wadliwe pozycje faktury: %d", dropped)
    return items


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
        seller=_text(item.get("sprzedawca")),
        seller_nip=_text(item.get("nip")),
        currency=_currency(item.get("waluta", "PLN")),  # stare źródła nie mają klucza
        needs_review=item.get("do_sprawdzenia") is True,
        items=_items(item.get("pozycje")),
        kind=_kind(item.get("rodzaj")),
        corrects=_text(item.get("koryguje")),
    )


def _kind(value: Any) -> str:
    if value not in (None, "faktura", "korekta"):
        log.warning("Nieznany rodzaj dokumentu, traktuję jak fakturę: %r", str(value)[:30])
    return "korekta" if value == "korekta" else "faktura"


def _load_source(directory: Path) -> tuple[list[Invoice], bool, str | None]:
    """Faktury źródła, czy plik wczytał się w całości (bez błędu i pominiętych pozycji) i data
    eksportu."""
    path = directory / FILE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], False, None
    except (OSError, ValueError, RecursionError) as exc:
        log.warning("Faktury: nieczytelny %s (%s)", path, type(exc).__name__)
        return [], False, None
    items = data.get("faktury") if isinstance(data, dict) else None
    if not isinstance(items, list):
        log.warning("Faktury: zły kształt %s (brak listy `faktury`)", path)
        return [], False, None
    parsed = [_invoice(directory.name, item) for item in items]
    out = [i for i in parsed if i is not None]
    if skipped := len(parsed) - len(out):
        log.warning("Faktury (%s): pominięte wadliwe pozycje: %d", directory.name, skipped)
    stamp = data.get("wygenerowano")
    return out, not skipped, _date(stamp[:10]) if isinstance(stamp, str) else None


def load(root: Path) -> Loaded:
    """Faktury ze wszystkich źródeł; brak katalogu albo pliku = nic, złe źródło pomijane."""
    if not root.is_dir():
        return Loaded()
    found = {
        directory.name: _load_source(directory)
        for directory in sorted(root.iterdir())
        if _SOURCE_RE.fullmatch(directory.name) and directory.is_dir()
    }
    return Loaded(
        (invoice for items, _, _ in found.values() for invoice in items),
        (source for source, (_, complete, _) in found.items() if complete),
        {source: stamp for source, (_, _, stamp) in found.items() if stamp},
    )


def _values(invoice: Invoice) -> dict[str, str | int | None]:
    """Kolumny tabeli `invoice` w zapisie bazy (kwoty jako kanoniczny tekst); bez pozycji."""
    values = {k: money.fmt(v) if isinstance(v, Decimal) else v for k, v in asdict(invoice).items()}
    del values["items"]
    values["needs_review"] = int(invoice.needs_review)
    return values


def _item_values(invoice: Invoice) -> list[tuple[str, str]]:
    return [(i.name, money.fmt(i.amount)) for i in invoice.items]


def _stored_items(conn: sqlite3.Connection, invoice_id: int) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT name, amount FROM invoice_item WHERE invoice_id = ? ORDER BY position",
        (invoice_id,),
    )
    return [(name, amount) for name, amount in rows]


def _write_items(conn: sqlite3.Connection, invoice_id: int, items: list[tuple[str, str]]) -> None:
    conn.execute("DELETE FROM invoice_item WHERE invoice_id = ?", (invoice_id,))
    conn.executemany(
        "INSERT INTO invoice_item (invoice_id, position, name, amount) VALUES (?, ?, ?, ?)",
        [(invoice_id, position, *item) for position, item in enumerate(items)],
    )


def store(conn: sqlite3.Connection, invoices: list[Invoice]) -> StoreResult:
    """Dodaj albo zaktualizuj po (źródło, numer); nic nie kasuje. Gdy `invoices` to wynik `load`,
    faktury nieobecne w kompletnie wczytanym pliku dostają `missing_since`. Transakcję otwiera
    wołający."""
    added = updated = 0
    for invoice in invoices:
        new = _values(invoice)
        items = _item_values(invoice)
        old = conn.execute(
            "SELECT * FROM invoice WHERE source = ? AND number = ?",
            (invoice.source, invoice.number),
        ).fetchone()
        now = db.now_iso()
        if old is None:
            row = {**new, "first_seen": now, "updated_at": now}
            cursor = conn.execute(
                f"INSERT INTO invoice ({', '.join(row)}) "
                f"VALUES ({', '.join(f':{k}' for k in row)})",
                row,
            )
            _write_items(conn, int(cursor.lastrowid or 0), items)
            added += 1
            continue
        new["pdf"] = new["pdf"] or old["pdf"]  # chwilowy brak PDF w eksporcie go nie gubi
        new["missing_since"] = None  # faktura wróciła do pliku
        items_changed = items != _stored_items(conn, old["id"])
        if not items_changed and all(old[k] == v for k, v in new.items()):
            continue
        row = {**new, "updated_at": now}
        conn.execute(
            f"UPDATE invoice SET {', '.join(f'{k} = :{k}' for k in row)} WHERE id = :id",
            {**row, "id": old["id"]},
        )
        if items_changed:
            _write_items(conn, old["id"], items)
        updated += 1
    if isinstance(invoices, Loaded):
        _mark_missing(conn, invoices)
        if invoices.exported:
            db.kv_set(conn, FEEDS_KEY, {**exported(conn), **invoices.exported})
    return StoreResult(added, updated)


def exported(conn: sqlite3.Connection) -> dict[str, str]:
    """Ostatnia znana data eksportu każdego źródła; zostaje, gdy plik zniknie albo się zepsuje."""
    return dict(db.kv_get(conn, FEEDS_KEY) or {})


def _mark_missing(conn: sqlite3.Connection, found: Loaded) -> None:
    present = {(i.source, i.number) for i in found}
    now = db.now_iso()
    for source in found.complete:
        rows = conn.execute(
            "SELECT id, number FROM invoice WHERE source = ? AND missing_since IS NULL", (source,)
        ).fetchall()
        conn.executemany(
            "UPDATE invoice SET missing_since = ? WHERE id = ?",
            [(now, r["id"]) for r in rows if (source, r["number"]) not in present],
        )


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
