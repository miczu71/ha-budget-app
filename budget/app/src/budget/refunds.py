"""Oczekiwane zwroty (M40): zgłoszenie przy wydatku albo z faktury korygującej, dopasowanie wpływu,
po terminie.

Transakcję otwiera wołający.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from budget import invoice_link, ledger, money
from budget.categorize.merchants import words
from budget.normalize import fold

DUE_AFTER = timedelta(days=14)  # domyślny termin od dziś
LATE = timedelta(days=30)  # wpływ po terminie jeszcze się liczy
TOLERANCE = Decimal("1.00")
CORRECTION_AGE = timedelta(days=60)  # starsze korekty nie tworzą oczekiwań
EARLY = timedelta(days=14)  # sklep bywa szybszy niż korekta, gdy zakupu nie znamy
MAX_DUE = timedelta(days=730)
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
    has_pdf: bool  # faktury korygującej
    matched_on: date | None  # dzień dopasowanego wpływu


def _has_open(conn: sqlite3.Connection, txn_id: int) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM refund_expect WHERE txn_id = ? AND status = 'open'", (txn_id,)
        ).fetchone()
    )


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
    if due_on > today + MAX_DUE:
        raise RefundError("Termin zwrotu może być najdalej za dwa lata.")
    if _has_open(conn, txn_id):
        raise RefundError("Za tę transakcję zwrot jest już oczekiwany.")
    cursor = conn.execute(
        "INSERT INTO refund_expect "
        "(txn_id, seller, amount, currency, bought_on, created_on, due_on, source, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', 'open')",
        (txn_id, seller, money.fmt(amount), currency, day, today.isoformat(), due_on.isoformat()),
    )
    return int(cursor.lastrowid or 0)


@dataclass(frozen=True)
class _Purchase:
    """Zakup, którego dotyczy korekta."""

    txn_id: int | None = None
    merchant: str | None = None
    bought_on: str | None = None


def _purchase(
    conn: sqlite3.Connection, source: str, corrects: str | None, nip: str | None
) -> _Purchase:
    """Zakup z faktury pierwotnej tego samego źródła: numer jak `corrects` (także z dopiskiem
    w nawiasie), zgodny NIP, gdy mają go obie. Brak albo więcej niż jedna = pusty."""
    if corrects is None:
        return _Purchase()
    suffixed = f"{corrects} ("
    found = conn.execute(
        "SELECT id, issued_on FROM invoice WHERE source = ? AND kind = 'faktura' "
        "AND (number = ? OR substr(number, 1, ?) = ?) "
        "AND (? IS NULL OR seller_nip IS NULL OR seller_nip = ?)",
        (source, corrects, len(suffixed), suffixed, nip, nip),
    ).fetchall()
    if len(found) != 1:
        return _Purchase()
    invoice_id, issued_on = found[0]
    paid = conn.execute(
        "SELECT t.id, t.merchant, coalesce(t.tx_date, t.booking_date) "
        "FROM txn_invoice l JOIN txn t ON t.id = l.txn_id WHERE l.invoice_id = ?",
        (invoice_id,),
    ).fetchone()
    return _Purchase(*paid) if paid else _Purchase(bought_on=issued_on)


def _adopt(
    conn: sqlite3.Connection, txn_id: int, invoice_id: int, amount: Decimal, currency: str
) -> bool:
    """Oczekiwanie w tej walucie zgłoszone już przy płatności (otwarte albo dopasowane na tę
    kwotę) przejmuje korektę."""
    rows = conn.execute(
        "SELECT id, amount, status FROM refund_expect WHERE txn_id = ? AND invoice_id IS NULL "
        "AND currency = ? AND status IN ('open', 'matched') ORDER BY status != 'open', id",
        (txn_id, currency),
    ).fetchall()
    found = next(
        (
            refund_id
            for refund_id, expected, status in rows
            if status == "open" or abs(Decimal(expected) - amount) <= TOLERANCE
        ),
        None,
    )
    if found is None:
        return False
    conn.execute("UPDATE refund_expect SET invoice_id = ? WHERE id = ?", (invoice_id, found))
    return True


def _resync(conn: sqlite3.Connection) -> None:
    """Otwarte oczekiwania z korekt idą za aktualnym połączeniem faktury pierwotnej (odłączenie
    złej płatności, późniejsze ręczne połączenie)."""
    rows = conn.execute(
        "SELECT r.id, r.txn_id, r.seller, r.bought_on, i.source, i.corrects, i.seller, "
        "i.seller_nip, i.issued_on FROM refund_expect r JOIN invoice i ON i.id = r.invoice_id "
        "WHERE r.status = 'open' AND r.source = 'correction'"
    ).fetchall()
    for rid, txn_id, name, day, source, corrects, seller, nip, issued_on in rows:
        bought = _purchase(conn, source, corrects, nip)
        new_txn = bought.txn_id
        if new_txn is not None and new_txn != txn_id and _has_open(conn, new_txn):
            new_txn = None
        new = (new_txn, bought.merchant or seller, bought.bought_on or issued_on)
        if new != (txn_id, name, day):
            conn.execute(
                "UPDATE refund_expect SET txn_id = ?, seller = ?, bought_on = ? WHERE id = ?",
                (*new, rid),
            )


def from_corrections(conn: sqlite3.Connection, today: date) -> int:
    """Oczekiwania zwrotów z faktur korygujących, które nie mają jeszcze żadnego (zamknięte nie
    wraca). Zwraca liczbę nowych."""
    _resync(conn)
    corrections = conn.execute(
        "SELECT id, source, corrects, seller, seller_nip, amount, currency, issued_on "
        "FROM invoice WHERE kind = 'korekta' AND currency != '' AND needs_review = 0 "
        "AND (issued_on IS NULL OR issued_on >= ?) "
        "AND id NOT IN (SELECT invoice_id FROM refund_expect WHERE invoice_id IS NOT NULL) "
        "ORDER BY issued_on, id",
        ((today - CORRECTION_AGE).isoformat(),),
    ).fetchall()
    added = 0
    for invoice_id, source, corrects, seller, nip, total, currency, issued_on in corrections:
        amount = Decimal(total)
        if amount <= 0:
            continue
        bought = _purchase(conn, source, corrects, nip)
        txn_id = bought.txn_id
        if txn_id is not None:
            if _adopt(conn, txn_id, invoice_id, amount, currency):
                continue
            if _has_open(conn, txn_id):
                txn_id = None  # jedno otwarte na zakup: zajęte przez inną korektę
        conn.execute(
            "INSERT INTO refund_expect (txn_id, invoice_id, seller, amount, currency, bought_on, "
            "created_on, due_on, source, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'correction', 'open')",
            (
                txn_id,
                invoice_id,
                bought.merchant or seller,
                money.fmt(amount),
                currency,
                bought.bought_on or issued_on,
                today.isoformat(),
                (today + DUE_AFTER).isoformat(),
            ),
        )
        added += 1
    return added


def seller_key(name: str | None) -> str | None:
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


def _same_seller(seller: str | None, key: str, merchant: str | None) -> bool:
    """To samo pierwsze nieogólne słowo albo marka z aliasów nazwy prawnej."""
    if seller_key(merchant) == key:
        return True
    text = fold(merchant)
    return any(
        re.search(rf"(?<![A-Z0-9]){re.escape(alias)}", text)
        for word in words(seller)
        for alias in invoice_link.ALIASES.get(word, ())
    )


def _reopen_lost(conn: sqlite3.Connection) -> None:
    """Dopasowane, których wpływ zniknął z księgi albo okazał się przelewem własnym."""
    conn.execute(
        "UPDATE OR IGNORE refund_expect SET status = 'open', matched_txn_id = NULL "
        "WHERE status = 'matched' AND (matched_txn_id IS NULL OR matched_txn_id IN "
        "(SELECT id FROM txn WHERE transfer_group IS NOT NULL))"
    )


def match(conn: sqlite3.Connection) -> int:
    """Otwarte oczekiwania (od najbliższego terminu) → najwcześniejszy pasujący, wolny wpływ tego
    samego sprzedawcy. Zwraca liczbę dopasowanych."""
    _reopen_lost(conn)
    matched = 0
    for r in _select(conn, "r.status = 'open'", "r.due_on, r.id"):
        seller = seller_key(r.seller)
        if seller is None:
            continue
        since = r.bought_on or r.created_on
        if r.source == "correction" and r.txn_id is None and r.bought_on is not None:
            since -= EARLY
        inflows = conn.execute(
            "SELECT id, amount, merchant FROM txn WHERE status = 'BOOK' AND currency = ? "
            "AND amount NOT LIKE '-%' AND transfer_group IS NULL "
            "AND coalesce(tx_date, booking_date) BETWEEN ? AND ? "
            "AND id NOT IN (SELECT matched_txn_id FROM refund_expect "
            "WHERE matched_txn_id IS NOT NULL) "
            "ORDER BY coalesce(tx_date, booking_date), id",
            (r.currency, since.isoformat(), (r.due_on + LATE).isoformat()),
        )
        found = next(
            (
                int(t)
                for t, amount, merchant in inflows
                if Decimal(amount) > 0
                and abs(Decimal(amount) - r.amount) <= TOLERANCE
                and _same_seller(r.seller, seller, merchant)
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
        "SELECT r.id, r.txn_id, r.invoice_id, r.seller, r.amount, r.currency, r.bought_on, "
        "r.created_on, r.due_on, r.source, r.status, r.matched_txn_id, "
        "coalesce(i.pdf, '') != '', coalesce(m.tx_date, m.booking_date) "
        "FROM refund_expect r LEFT JOIN invoice i ON i.id = r.invoice_id "
        f"LEFT JOIN txn m ON m.id = r.matched_txn_id WHERE {where} ORDER BY {order}",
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
            bool(pdf),
            date.fromisoformat(matched_on[:10]) if matched_on else None,
        )
        for rid, txn_id, invoice_id, seller, amount, currency, bought, created, due, source,
        status, matched, pdf, matched_on in rows
    ]  # fmt: skip


def overdue(conn: sqlite3.Connection, today: date) -> list[Refund]:
    """Otwarte po terminie (w dniu terminu jeszcze nie)."""
    return _select(
        conn, "r.status = 'open' AND r.due_on < ?", "r.due_on, r.id", (today.isoformat(),)
    )


def unpushed(conn: sqlite3.Connection, today: date) -> list[Refund]:
    """Po terminie i jeszcze bez pusha."""
    where = "r.status = 'open' AND r.due_on < ? AND r.pushed_on IS NULL"
    return _select(conn, where, "r.due_on, r.id", (today.isoformat(),))


def mark_pushed(conn: sqlite3.Connection, refund_id: int, today: date) -> None:
    conn.execute(
        "UPDATE refund_expect SET pushed_on = ? WHERE id = ?", (today.isoformat(), refund_id)
    )


def current_by_txn(conn: sqlite3.Connection) -> dict[int, Refund]:
    """Otwarte albo dopasowane oczekiwanie przy płatności, po id transakcji (otwarte wygrywa)."""
    where = "r.status IN ('open', 'matched') AND r.txn_id IS NOT NULL"
    found = _select(conn, where, "r.status = 'open', r.id")
    return {r.txn_id: r for r in found if r.txn_id is not None}


def close(conn: sqlite3.Connection, refund_id: int) -> None:
    """Ręczne zamknięcie."""
    changed = conn.execute(
        "UPDATE refund_expect SET status = 'closed' WHERE id = ?", (refund_id,)
    ).rowcount
    if not changed:
        raise RefundError("Nie ma takiego oczekiwanego zwrotu.")


def listing(conn: sqlite3.Connection) -> list[Refund]:
    """Wszystkie, otwarte najpierw, od najbliższego terminu."""
    return _select(conn, "1", "r.status != 'open', r.due_on, r.id")
