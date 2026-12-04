"""Faktury za media (M37 E4): dopasowanie faktur z magazynu (`invoices`) do płatności.

Płatność to zaksięgowany wydatek, którego opis wskazuje dostawcę. Najpierw numer faktury w tytule
(łączy przy dowolnej kwocie i dacie; różnicę widać w panelu), potem kwota: co do grosza albo ze
znaną opłatą dostawcy, w dniach od wystawienia do terminu + 3. Zawsze tylko para jednoznaczna po
obu stronach; resztę wybiera użytkownik w karcie transakcji. Kategorii transakcji nie ruszamy.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from budget import ledger
from budget.normalize import fold
from budget.recurring import series as S
from budget.snapshot import Snapshot

AFTER_DUE = timedelta(days=3)
MIN_NUMBER = 6  # krótszego numeru nie szukamy w tytułach


@dataclass(frozen=True)
class Vendor:
    label: str
    patterns: tuple[str, ...]  # w tekście wydatku po `fold`
    fee: Decimal | None = None  # stała opłata doliczana do kwoty faktury


VENDORS = {
    "tauron": Vendor("Tauron", ("tauron",), Decimal("1.24")),
    "mpwik": Vendor("MPWiK", ("mpwik", "wodociag")),
}


LABELS = {"poczta": "Z poczty"}  # źródła bez jednego dostawcy


def label(source: str) -> str:
    vendor = VENDORS.get(source)
    return vendor.label if vendor else LABELS.get(source, source.upper())


@dataclass(frozen=True)
class MatchResult:
    linked: int
    ambiguous: int
    unmatched: int


@dataclass(frozen=True)
class Linked:
    invoice_id: int
    source: str
    number: str
    amount: Decimal  # kwota faktury (przelewu)
    diff: Decimal  # zapłacono − kwota faktury
    pdf: bool


@dataclass(frozen=True)
class Choice:
    """Wolna faktura (bez płatności)."""

    id: int
    source: str
    number: str
    issued_on: date | None
    due_on: date | None
    amount: Decimal

    @property
    def label(self) -> str:
        return label(self.source)


@dataclass(frozen=True)
class Bill:
    """Faktura do zapłaty (prognoza, M37 E5)."""

    invoice_id: int
    source: str
    due_on: date | None
    amount: Decimal  # do zapłaty

    @property
    def label(self) -> str:
        return label(self.source)


@dataclass(frozen=True)
class _Payment:
    id: int
    day: date | None
    paid: Decimal  # dodatnia
    texts: tuple[str, str]  # opis, kontrahent


def _payments(conn: sqlite3.Connection, source: str, txn_id: int | None = None) -> list[_Payment]:
    """Niepołączone płatności dostawcy (wszystkie albo tylko `txn_id`)."""
    sql = (
        "SELECT id, coalesce(tx_date, booking_date), amount, description, counterparty_name "
        f"FROM txn WHERE {ledger.expense_where(VENDORS[source].patterns)} "
        "AND id NOT IN (SELECT txn_id FROM txn_invoice)"
    )
    args: tuple[int, ...] = ()
    if txn_id is not None:
        sql, args = f"{sql} AND id = ?", (txn_id,)
    return [
        _Payment(
            int(t),
            date.fromisoformat(day) if day else None,
            -Decimal(amount),
            (description or "", counterparty or ""),
        )
        for t, day, amount, description, counterparty in conn.execute(sql, args)
    ]


def _free(conn: sqlite3.Connection) -> list[Choice]:
    """Faktury do dopasowania: znane źródło, dodatnia kwota, bez płatności; od najnowszej."""
    rows = conn.execute(
        "SELECT id, source, number, issued_on, due_on, amount FROM invoice "
        "WHERE id NOT IN (SELECT invoice_id FROM txn_invoice) ORDER BY issued_on DESC, id DESC"
    )
    return [
        Choice(
            int(i),
            source,
            number,
            date.fromisoformat(issued) if issued else None,
            date.fromisoformat(due) if due else None,
            Decimal(amount),
        )
        for i, source, number, issued, due, amount in rows
        if source in VENDORS and Decimal(amount) > 0
    ]


def unpaid(conn: sqlite3.Connection) -> list[Bill]:
    """Faktury nieopłacone albo częściowo, z dodatnim „do zapłaty” (każde źródło), obecne w pliku
    źródła; od najstarszego terminu. Sam brak powiązania nie wystarcza. Połączona z płatnością
    zostaje tylko częściowo opłacona, gdy płatność jest mniejsza niż kwota faktury. Tylko PLN: inna
    albo nieznana waluta nie może udawać złotych."""
    rows = conn.execute(
        "SELECT i.id, i.source, i.due_on, i.due_amount, i.status, i.amount, t.amount "
        "FROM invoice i LEFT JOIN txn_invoice l ON l.invoice_id = i.id "
        "LEFT JOIN txn t ON t.id = l.txn_id "
        "WHERE i.status IN ('nieoplacona', 'czesciowo') AND i.missing_since IS NULL "
        "AND i.currency = 'PLN' "
        "ORDER BY i.due_on, i.id"
    )
    return [
        Bill(int(i), source, date.fromisoformat(due) if due else None, Decimal(due_amount))
        for i, source, due, due_amount, status, amount, paid in rows
        if Decimal(due_amount) > 0
        and (paid is None or (status == "czesciowo" and -Decimal(paid) < Decimal(amount)))
    ]


def vendor_series(snap: Snapshot) -> dict[int, str]:
    """Aktywne serie wydatkowe dostawców: id serii → źródło. Seria, której transakcja ma fakturę
    źródła, a bez tego — której nazwa zawiera wzorzec dostawcy."""
    linked = {
        int(t): str(source)
        for t, source in snap.conn.execute(
            "SELECT l.txn_id, i.source FROM txn_invoice l JOIN invoice i ON i.id = l.invoice_id"
        )
        if source in VENDORS
    }
    members = snap.members()
    out: dict[int, str] = {}
    for s in S.all_series(snap.conn, ("active",)):
        if s.direction != "out":
            continue
        name = fold(s.name)
        found = next(
            (linked[t.id] for t in reversed(members.get(s.id, [])) if t.id in linked),
            None,
        ) or next(
            (src for src, v in VENDORS.items() if any(fold(p) in name for p in v.patterns)),
            None,
        )
        if found:
            out[s.id] = found
    return out


def _number_re(number: str) -> re.Pattern[str] | None:
    """Numer w tytule: te same grupy znaków, dowolne separatory (bank zmienia `/` na `-`);
    przed i po całości nie stoi litera ani cyfra."""
    groups = re.findall(r"[^\W_]+", number)
    if sum(map(len, groups)) < MIN_NUMBER:
        return None
    body = r"[\W_]*".join(map(re.escape, groups))
    return re.compile(rf"(?<![^\W_]){body}(?![^\W_])", re.IGNORECASE)


def _names(pattern: re.Pattern[str] | None, payment: _Payment) -> bool:
    return pattern is not None and any(pattern.search(t) for t in payment.texts)


def _amount_fits(invoice: Choice, payment: _Payment) -> bool:
    """Kwota co do grosza (albo z opłatą dostawcy) i dzień w oknie od wystawienia do terminu + 3."""
    issued = invoice.issued_on
    if issued is None or payment.day is None:
        return False
    if not issued <= payment.day <= (invoice.due_on or issued) + AFTER_DUE:
        return False
    fee = VENDORS[invoice.source].fee
    return payment.paid == invoice.amount or (
        fee is not None and payment.paid == invoice.amount + fee
    )


def _rejected(conn: sqlite3.Connection) -> set[tuple[int, int]]:
    return {
        (int(t), int(i))
        for t, i in conn.execute("SELECT txn_id, invoice_id FROM txn_invoice_reject")
    }


def _link_unique(conn: sqlite3.Connection, found: dict[int, list[int]]) -> dict[int, int]:
    """Łączy pary jednoznaczne po obu stronach (`found`: faktura → transakcje); zwraca
    faktura → transakcja."""
    claims = Counter(t for tids in found.values() for t in tids)
    pairs = {i: tids[0] for i, tids in found.items() if len(tids) == 1 and claims[tids[0]] == 1}
    for invoice_id, txn_id in pairs.items():
        _link(conn, txn_id, invoice_id, "auto")
    return pairs


def match(conn: sqlite3.Connection) -> MatchResult:
    """Dwa przebiegi (po numerze, potem po kwocie). Transakcję otwiera wołający."""
    free = _free(conn)
    payments = {s: _payments(conn, s) for s in {i.source for i in free}}
    rejected = _rejected(conn)
    by_number: dict[int, list[int]] = {}
    for i in free:
        pattern = _number_re(i.number)
        by_number[i.id] = [
            p.id for p in payments[i.source] if _names(pattern, p) and (p.id, i.id) not in rejected
        ]
    linked = _link_unique(conn, by_number)
    used = set(linked.values())

    # płatność z numerem którejkolwiek faktury dostawcy nie łączy się po samej kwocie
    plain: dict[str, list[_Payment]] = {}
    for source, found in payments.items():
        numbers = [
            _number_re(str(n))
            for (n,) in conn.execute("SELECT number FROM invoice WHERE source = ?", (source,))
        ]
        plain[source] = [
            p for p in found if p.id not in used and not any(_names(n, p) for n in numbers)
        ]
    by_amount = {
        i.id: [p.id for p in plain[i.source] if _amount_fits(i, p) and (p.id, i.id) not in rejected]
        for i in free
        if not by_number[i.id]  # z numerem w tytułach: tylko numer albo wybór użytkownika
    }
    linked |= _link_unique(conn, by_amount)

    used = set(linked.values())
    left = [i.id for i in free if i.id not in linked]
    ambiguous = sum(1 for i in left if set(by_number[i] + by_amount.get(i, [])) - used)
    return MatchResult(len(linked), ambiguous, len(left) - ambiguous)


def links(conn: sqlite3.Connection, txn_ids: list[int] | None = None) -> dict[int, Linked]:
    """Transakcja → faktura (wszystkie albo tylko `txn_ids`)."""
    sql = (
        "SELECT l.txn_id, t.amount, i.id, i.source, i.number, i.amount, i.pdf "
        "FROM txn_invoice l JOIN txn t ON t.id = l.txn_id JOIN invoice i ON i.id = l.invoice_id"
    )
    args = list(txn_ids or [])
    if txn_ids is not None:
        sql += f" WHERE l.txn_id IN ({','.join('?' * len(args))})"
    return {
        int(t): Linked(
            int(i), source, number, Decimal(amount), -Decimal(paid) - Decimal(amount), bool(pdf)
        )
        for t, paid, i, source, number, amount, pdf in conn.execute(sql, args)
    }


def choices(conn: sqlite3.Connection, txn_id: int) -> list[Choice]:
    """Wolne faktury pasujące do tej (niepołączonej) płatności dostawcy: numer albo kwota
    w oknie, bez odrzuconych — wybór przy niejednoznacznych."""
    found = {s: p[0] for s in VENDORS if (p := _payments(conn, s, txn_id))}
    if not found:
        return []
    rejected = _rejected(conn)
    return [
        i
        for i in _free(conn)
        if i.source in found
        and (txn_id, i.id) not in rejected
        and (_names(_number_re(i.number), found[i.source]) or _amount_fits(i, found[i.source]))
    ]


def choose(conn: sqlite3.Connection, txn_id: int, invoice_id: int) -> bool:
    """Ręczny wybór faktury; False, gdy tej faktury nie ma wśród `choices`."""
    if all(c.id != invoice_id for c in choices(conn, txn_id)):
        return False
    _link(conn, txn_id, invoice_id, "chosen")
    return True


def unlink(conn: sqlite3.Connection, txn_id: int) -> None:
    """„To nie ta faktura”: odłącza i zapamiętuje parę."""
    row = conn.execute("SELECT invoice_id FROM txn_invoice WHERE txn_id = ?", (txn_id,)).fetchone()
    if row is None:
        return
    conn.execute("DELETE FROM txn_invoice WHERE txn_id = ?", (txn_id,))
    conn.execute("INSERT OR IGNORE INTO txn_invoice_reject VALUES (?, ?)", (txn_id, row[0]))


def _link(conn: sqlite3.Connection, txn_id: int, invoice_id: int, status: str) -> None:
    conn.execute(
        "INSERT INTO txn_invoice (txn_id, invoice_id, status) VALUES (?, ?, ?)",
        (txn_id, invoice_id, status),
    )
