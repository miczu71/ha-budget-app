"""Oczekiwane zwroty (M40): zgłoszenie przy wydatku, dopasowanie wpływu, po terminie.

Transakcję otwiera wołający.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from budget import invoice_link, ledger, money
from budget.categorize.merchants import words

DUE_AFTER = timedelta(days=14)  # domyślny termin od dziś
LATE = timedelta(days=30)  # wpływ po terminie jeszcze się liczy
TOLERANCE = Decimal("1.00")
MIN_WORD = 3
# ponad `invoice_link.GENERIC`: skróty i odmiany form firmy, które nie wskazują sprzedawcy
_GENERIC_WORDS = "PPHU PPH PHU PHUP PUH FHU FHUP ZOO SPZOO HANDLOWA HANDLOWY USLUGOWA USLUGOWO"
GENERIC = invoice_link.GENERIC | frozenset(_GENERIC_WORDS.split())


class RefundError(ValueError):
    pass


@dataclass(frozen=True)
class Refund:
    id: int
    txn_id: int | None
    invoice_id: int | None
    seller: str | None
    amount: Decimal
    currency: str
    bought_on: date | None
    created_on: date
    due_on: date
    source: str
    status: str
    matched_txn_id: int | None


def expect(
    conn: sqlite3.Connection,
    txn_id: int,
    amount: Decimal | None,
    today: date,
    due_on: date | None = None,
) -> int:
    """Oczekiwanie zwrotu za zaksięgowany wydatek (domyślnie cała kwota, termin za 14 dni);
    zwraca id."""
    row = conn.execute(
        "SELECT amount, currency, merchant, coalesce(tx_date, booking_date) FROM txn "
        f"WHERE id = ? AND {ledger.EXPENSE_WHERE}",
        (txn_id,),
    ).fetchone()
    if row is None:
        raise RefundError("Zwrotu można oczekiwać tylko za zaksięgowany wydatek.")
    paid, currency, seller, day = row
    full = abs(Decimal(paid))
    if amount is None:
        amount = full
    if not amount.is_finite() or amount != amount.quantize(money.CENT) or not 0 < amount <= full:
        raise RefundError("Kwota zwrotu musi być większa od zera i nie większa niż wydatek.")
    due_on = due_on or today + DUE_AFTER
    if due_on < today:
        raise RefundError("Termin zwrotu nie może być w przeszłości.")
    if conn.execute(
        "SELECT 1 FROM refund_expect WHERE txn_id = ? AND status = 'open'", (txn_id,)
    ).fetchone():
        raise RefundError("Za tę transakcję zwrot jest już oczekiwany.")
    cursor = conn.execute(
        "INSERT INTO refund_expect "
        "(txn_id, seller, amount, currency, bought_on, created_on, due_on, source, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', 'open')",
        (txn_id, seller, money.fmt(amount), currency, day, today.isoformat(), due_on.isoformat()),
    )
    return int(cursor.lastrowid or 0)


def _seller_key(name: str | None) -> str | None:
    """Pierwsze nieogólne słowo nazwy od `MIN_WORD` znaków (None = nie ma po czym porównać)."""
    return next(
        (
            w
            for w in words(name)
            if len(w) >= MIN_WORD
            and w not in GENERIC
            and not w.startswith(invoice_link.GENERIC_STEMS)
        ),
        None,
    )


def match(conn: sqlite3.Connection) -> int:
    """Otwarte oczekiwania (od najbliższego terminu) → najwcześniejszy pasujący, wolny wpływ tego
    samego sprzedawcy. Zwraca liczbę dopasowanych."""
    matched = 0
    for r in _select(conn, "status = 'open'", "due_on, id"):
        seller = _seller_key(r.seller)
        if seller is None:
            continue
        inflows = conn.execute(
            "SELECT id, amount, merchant FROM txn WHERE status = 'BOOK' AND currency = ? "
            "AND amount NOT LIKE '-%' AND transfer_group IS NULL "
            "AND coalesce(tx_date, booking_date) BETWEEN ? AND ? "
            "AND id NOT IN (SELECT matched_txn_id FROM refund_expect "
            "WHERE matched_txn_id IS NOT NULL) "
            "ORDER BY coalesce(tx_date, booking_date), id",
            (r.currency, (r.bought_on or r.created_on).isoformat(), (r.due_on + LATE).isoformat()),
        )
        found = next(
            (
                int(t)
                for t, amount, merchant in inflows
                if Decimal(amount) > 0
                and abs(Decimal(amount) - r.amount) <= TOLERANCE
                and _seller_key(merchant) == seller
            ),
            None,
        )
        if found is not None:
            conn.execute(
                "UPDATE refund_expect SET status = 'matched', matched_txn_id = ? WHERE id = ?",
                (found, r.id),
            )
            matched += 1
    return matched


def _select(
    conn: sqlite3.Connection, where: str, order: str, args: tuple[str, ...] = ()
) -> list[Refund]:
    rows = conn.execute(
        "SELECT id, txn_id, invoice_id, seller, amount, currency, bought_on, created_on, due_on, "
        f"source, status, matched_txn_id FROM refund_expect WHERE {where} ORDER BY {order}",
        args,
    ).fetchall()
    return [
        Refund(
            int(rid),
            txn_id,
            invoice_id,
            seller,
            Decimal(amount),
            currency,
            date.fromisoformat(bought) if bought else None,
            date.fromisoformat(created),
            date.fromisoformat(due),
            source,
            status,
            matched,
        )
        for rid, txn_id, invoice_id, seller, amount, currency, bought, created, due, source,
        status, matched in rows
    ]  # fmt: skip


def overdue(conn: sqlite3.Connection, today: date) -> list[Refund]:
    """Otwarte po terminie (w dniu terminu jeszcze nie)."""
    return _select(conn, "status = 'open' AND due_on < ?", "due_on, id", (today.isoformat(),))


def close(conn: sqlite3.Connection, refund_id: int) -> None:
    """Ręczne zamknięcie."""
    changed = conn.execute(
        "UPDATE refund_expect SET status = 'closed' WHERE id = ?", (refund_id,)
    ).rowcount
    if not changed:
        raise RefundError("Nie ma takiego oczekiwanego zwrotu.")


def listing(conn: sqlite3.Connection) -> list[Refund]:
    """Wszystkie, otwarte najpierw, od najbliższego terminu."""
    return _select(conn, "1", "status != 'open', due_on, id")
