"""Gwarancje (M40): propozycje z faktur za elektronikę i wyposażenie, akceptacja, kończące się.

Transakcję otwiera wołający.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from budget import invoice_link, money
from budget.spending import shift_months

CATEGORIES = (161, 122)  # Elektronika, Wyposażenie i remont
THRESHOLD = Decimal("200.00")
DEFAULT_MONTHS = 24
MAX_MONTHS = 240
WHOLE = -1  # `position` propozycji z całej faktury (bez pozycji)


class WarrantyError(ValueError):
    pass


@dataclass(frozen=True)
class Warranty:
    id: int
    txn_id: int
    invoice_id: int
    position: int
    item: str
    amount: Decimal
    bought_on: date | None
    months: int
    ends_on: date | None
    status: str
    has_pdf: bool


def propose(conn: sqlite3.Connection) -> int:
    """Nowe propozycje z faktur w złotych (bez korekt) połączonych z płatnością w `CATEGORIES`
    (także częścią podziału): pozycje od `THRESHOLD`, bez pozycji cała faktura. Propozycje,
    których płatność i faktura przestały spełniać te warunki, znikają. Istniejące (też
    odrzucone) nie wracają. Gdy faktura dostała pozycje, propozycja całości znika, a rozstrzygnięta
    całość (aktywna, odrzucona) blokuje pozycje. Zwraca liczbę nowych."""
    marks = ",".join("?" * len(CATEGORIES))
    qualifying = (
        "FROM txn_invoice l JOIN txn t ON t.id = l.txn_id JOIN invoice i ON i.id = l.invoice_id "
        f"WHERE i.currency = 'PLN' AND i.kind != 'korekta' "
        f"AND (t.category_id IN ({marks}) OR EXISTS "
        f"(SELECT 1 FROM txn_split s WHERE s.txn_id = t.id AND s.category_id IN ({marks})))"
    )
    found = conn.execute(
        "SELECT t.id, coalesce(t.tx_date, t.booking_date), i.id, i.source, i.seller, "
        f"coalesce(i.gross, i.amount) {qualifying} ORDER BY i.id",
        CATEGORIES * 2,
    ).fetchall()
    wanted: list[tuple[int, int, int, str, str, str | None]] = []
    for txn_id, day, invoice_id, source, seller, total in found:
        items = conn.execute(
            "SELECT position, name, amount FROM invoice_item "
            "WHERE invoice_id = ? ORDER BY position",
            (invoice_id,),
        ).fetchall()
        if items:
            if conn.execute(
                "SELECT 1 FROM warranty WHERE invoice_id = ? AND position = ? "
                "AND status != 'proposed'",
                (invoice_id, WHOLE),
            ).fetchone():
                continue
        elif conn.execute(
            "SELECT 1 FROM warranty WHERE invoice_id = ? AND position != ? "
            "AND status != 'proposed'",
            (invoice_id, WHOLE),
        ).fetchone():
            continue
        else:
            items = [(WHOLE, seller or invoice_link.label(source), total)]
        wanted += [
            (txn_id, invoice_id, position, name, money.fmt(Decimal(amount)), day)
            for position, name, amount in items
            if Decimal(amount) >= THRESHOLD
        ]
    # propozycje są pochodne: nieaktualne (para, pozycja, nazwa, kwota) znikają
    keep = {w[:5] for w in wanted}
    stale = [
        (row[0],)
        for row in conn.execute(
            "SELECT id, txn_id, invoice_id, position, item, amount FROM warranty "
            "WHERE status = 'proposed'"
        )
        if tuple(row[1:]) not in keep
    ]
    conn.executemany("DELETE FROM warranty WHERE id = ?", stale)
    added = 0
    for row in wanted:
        added += conn.execute(
            "INSERT OR IGNORE INTO warranty "
            "(txn_id, invoice_id, position, item, amount, bought_on, months, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed')",
            (*row, DEFAULT_MONTHS),
        ).rowcount
    return added


def accept(conn: sqlite3.Connection, warranty_id: int, months: int = DEFAULT_MONTHS) -> None:
    """Propozycja → aktywna gwarancja na `months` miesięcy od zakupu; na aktywnej zmienia okres."""
    if not 1 <= months <= MAX_MONTHS:
        raise WarrantyError(f"Okres gwarancji: od 1 do {MAX_MONTHS} miesięcy.")
    row = conn.execute(
        "SELECT bought_on FROM warranty WHERE id = ? AND status IN ('proposed', 'active')",
        (warranty_id,),
    ).fetchone()
    if row is None:
        raise WarrantyError("Nie ma takiej gwarancji.")
    if row[0] is None:
        raise WarrantyError("Brak daty zakupu.")
    ends_on = shift_months(date.fromisoformat(row[0]), months)
    conn.execute(
        "UPDATE warranty SET status = 'active', months = ?, ends_on = ? WHERE id = ?",
        (months, ends_on.isoformat(), warranty_id),
    )


def reject(conn: sqlite3.Connection, warranty_id: int) -> None:
    changed = conn.execute(
        "UPDATE warranty SET status = 'rejected', ends_on = NULL WHERE id = ?", (warranty_id,)
    ).rowcount
    if not changed:
        raise WarrantyError("Nie ma takiej gwarancji.")


def _select(
    conn: sqlite3.Connection, where: str, args: tuple[str, ...] = (), order: str = "w.id"
) -> list[Warranty]:
    rows = conn.execute(
        "SELECT w.id, w.txn_id, w.invoice_id, w.position, w.item, w.amount, w.bought_on, "
        "w.months, w.ends_on, w.status, coalesce(i.pdf, '') != '' "
        f"FROM warranty w JOIN invoice i ON i.id = w.invoice_id WHERE {where} ORDER BY {order}",
        args,
    )
    return [
        Warranty(
            int(wid),
            int(txn_id),
            int(invoice_id),
            int(position),
            item,
            Decimal(amount),
            date.fromisoformat(bought) if bought else None,
            int(months),
            date.fromisoformat(ends) if ends else None,
            status,
            bool(pdf),
        )
        for wid, txn_id, invoice_id, position, item, amount, bought, months, ends, status,
        pdf in rows
    ]  # fmt: skip


def proposed_count(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute("SELECT count(*) FROM warranty WHERE status = 'proposed'").fetchone()[0]
    )


def ending(conn: sqlite3.Connection, today: date, days: int = 30) -> list[Warranty]:
    """Aktywne gwarancje kończące się od dziś do `days` dni, od najbliższej."""
    return _select(
        conn,
        "w.status = 'active' AND w.ends_on BETWEEN ? AND ?",
        (today.isoformat(), (today + timedelta(days=days)).isoformat()),
        "w.ends_on, w.id",
    )


def listing(conn: sqlite3.Connection) -> list[Warranty]:
    """Propozycje (od najnowszego zakupu), potem aktywne (od najbliższego końca)."""
    return _select(
        conn,
        "w.status IN ('proposed', 'active')",
        order="w.status = 'active', w.ends_on, w.bought_on DESC, w.id",
    )
