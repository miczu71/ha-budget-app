"""Gwarancje z faktur (M40 E1): propozycje, akceptacja, kończące się."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from budget import invoice_link, invoices, ledger, refunds, warranty
from budget.service import Service

from .test_categorize_engine import add, conn
from .test_web import service

__all__ = ["conn", "service"]

ELECTRONICS, HOME, OTHER = 161, 122, 111


def inv(
    conn: sqlite3.Connection,
    number: str = "FV/TEST/1/26",
    amount: str = "500.00",
    *,
    items: tuple[tuple[str, str], ...] = (),
    gross: str | None = None,
    currency: str = "PLN",
    seller: str | None = "Sklep X",
    pdf: str | None = None,
    kind: str = "faktura",
) -> int:
    invoice = invoices.Invoice(
        source="poczta",
        number=number,
        issued_on="2026-09-01",
        due_on=None,
        amount=Decimal(amount),
        due_amount=Decimal(amount),
        gross=Decimal(gross) if gross else None,
        status="oplacona",
        period_from=None,
        period_to=None,
        pdf=pdf,
        seller=seller,
        currency=currency,
        kind=kind,
        items=tuple(invoices.Item(name, Decimal(value)) for name, value in items),
    )
    with ledger.transaction(conn):
        invoices.store(conn, [invoice])
    row = conn.execute("SELECT id FROM invoice WHERE number = ?", (number,)).fetchone()
    return int(row[0])


def bought(
    conn: sqlite3.Connection,
    invoice_id: int,
    amount: str = "-500.00",
    *,
    category: int | None = ELECTRONICS,
    day: str = "2026-09-10",
) -> int:
    txn_id = add(conn, amount, description=f"SKLEP X {invoice_id}", day=day, category_id=category)
    conn.execute("INSERT INTO txn_invoice VALUES (?, ?, 'auto')", (txn_id, invoice_id))
    return txn_id


def proposals(conn: sqlite3.Connection) -> list[tuple[int, str, Decimal]]:
    return sorted((w.position, w.item, w.amount) for w in warranty.listing(conn))


def one(conn: sqlite3.Connection, day: str = "2026-09-10") -> int:
    bought(conn, inv(conn), day=day)
    warranty.propose(conn)
    return warranty.listing(conn)[0].id


# --- propose --------------------------------------------------------------------------------


def test_propose_items_from_threshold(conn: sqlite3.Connection) -> None:
    items = (("Kabel", "199.99"), ("Monitor", "200.00"), ("Laptop", "3000.00"))
    invoice_id = inv(conn, amount="3399.99", items=items, pdf="a.pdf")
    txn_id = bought(conn, invoice_id, "-3399.99")
    assert warranty.propose(conn) == 2
    assert proposals(conn) == [
        (1, "Monitor", Decimal("200.00")),
        (2, "Laptop", Decimal("3000.00")),
    ]
    first = warranty.listing(conn)[0]
    assert (first.txn_id, first.invoice_id) == (txn_id, invoice_id)
    assert (first.bought_on, first.months, first.ends_on) == (date(2026, 9, 10), 24, None)
    assert (first.status, first.has_pdf) == ("proposed", True)


@pytest.mark.parametrize(("amount", "found"), [("199.99", 0), ("200.00", 1)])
def test_propose_without_items_threshold(conn: sqlite3.Connection, amount: str, found: int) -> None:
    bought(conn, inv(conn, amount=amount), f"-{amount}")
    assert warranty.propose(conn) == found
    assert proposals(conn) == ([(-1, "Sklep X", Decimal(amount))] if found else [])


def test_propose_without_items_prefers_gross(conn: sqlite3.Connection) -> None:
    bought(conn, inv(conn, amount="150.00", gross="250.00"))
    warranty.propose(conn)
    assert proposals(conn) == [(-1, "Sklep X", Decimal("250.00"))]
    assert warranty.listing(conn)[0].has_pdf is False


def test_propose_without_seller_uses_source_label(conn: sqlite3.Connection) -> None:
    bought(conn, inv(conn, seller=None))
    warranty.propose(conn)
    assert warranty.listing(conn)[0].item == "Z poczty"


def test_propose_items_all_below_threshold_gives_nothing(conn: sqlite3.Connection) -> None:
    bought(conn, inv(conn, items=(("Kabel", "150.00"), ("Mysz", "150.00"))))
    assert warranty.propose(conn) == 0


@pytest.mark.parametrize("category", [OTHER, None])
def test_propose_skips_other_category(conn: sqlite3.Connection, category: int | None) -> None:
    bought(conn, inv(conn), category=category)
    assert warranty.propose(conn) == 0


def test_propose_home_category(conn: sqlite3.Connection) -> None:
    bought(conn, inv(conn), category=HOME)
    assert warranty.propose(conn) == 1


def test_propose_split_part_in_category(conn: sqlite3.Connection) -> None:
    txn_id = bought(conn, inv(conn), category=OTHER)
    conn.executemany(
        "INSERT INTO txn_split VALUES (?, ?, ?, ?, 'manual')",
        [(txn_id, 0, OTHER, "-300.00"), (txn_id, 1, HOME, "-200.00")],
    )
    assert warranty.propose(conn) == 1


def test_propose_skips_foreign_currency_and_unlinked(conn: sqlite3.Connection) -> None:
    bought(conn, inv(conn, currency="EUR"))
    inv(conn, "FV/TEST/2/26")  # bez płatności
    assert warranty.propose(conn) == 0


def test_propose_again_adds_nothing_and_keeps_rejected(conn: sqlite3.Connection) -> None:
    bought(conn, inv(conn, items=(("Monitor", "250.00"), ("Laptop", "250.00"))))
    assert warranty.propose(conn) == 2
    first, second = warranty.listing(conn)
    warranty.reject(conn, first.id)
    warranty.accept(conn, second.id)
    assert warranty.propose(conn) == 0
    assert [(w.id, w.status) for w in warranty.listing(conn)] == [(second.id, "active")]


def test_deleted_transaction_removes_warranty(conn: sqlite3.Connection) -> None:
    one(conn)
    conn.execute("DELETE FROM txn")
    assert warranty.listing(conn) == []


def test_items_replace_whole_invoice_proposal(conn: sqlite3.Connection) -> None:
    txn_id = bought(conn, inv(conn))
    warranty.propose(conn)
    inv(conn, items=(("Monitor", "300.00"), ("Kabel", "200.00")))
    assert warranty.propose(conn) == 2
    assert proposals(conn) == [(0, "Monitor", Decimal("300.00")), (1, "Kabel", Decimal("200.00"))]
    assert {w.txn_id for w in warranty.listing(conn)} == {txn_id}


def test_items_below_threshold_drop_whole_invoice_proposal(conn: sqlite3.Connection) -> None:
    bought(conn, inv(conn))
    warranty.propose(conn)
    inv(conn, items=(("Kabel", "150.00"),))
    assert warranty.propose(conn) == 0
    assert warranty.listing(conn) == []


@pytest.mark.parametrize("decide", [warranty.accept, warranty.reject])
def test_decided_whole_invoice_blocks_items(
    conn: sqlite3.Connection, decide: Callable[[sqlite3.Connection, int], None]
) -> None:
    decide(conn, one(conn))
    before = warranty.listing(conn)
    inv(conn, items=(("Monitor", "300.00"),))
    assert warranty.propose(conn) == 0
    assert warranty.listing(conn) == before
    assert conn.execute("SELECT count(*) FROM warranty").fetchone()[0] == 1


# --- „to nie ta faktura” --------------------------------------------------------------------


def test_unlink_invoice_drops_proposed_and_active(conn: sqlite3.Connection) -> None:
    items = (("A", "250.00"), ("B", "250.00"), ("C", "250.00"))
    txn_id = bought(conn, inv(conn, items=items))
    other = bought(conn, inv(conn, "FV/TEST/2/26"))
    warranty.propose(conn)
    ids = {w.item: w.id for w in warranty.listing(conn)}
    warranty.accept(conn, ids["B"])
    warranty.reject(conn, ids["C"])
    invoice_link.unlink(conn, txn_id)
    assert [w.txn_id for w in warranty.listing(conn)] == [other]
    left = conn.execute("SELECT item, status FROM warranty WHERE txn_id = ?", (txn_id,))
    assert [tuple(r) for r in left] == [("C", "rejected")]


# --- propozycje przestarzałe (M40 E2) -------------------------------------------------------


def _relink(conn: sqlite3.Connection, old: int, invoice_id: int) -> int:
    conn.execute("DELETE FROM txn_invoice WHERE txn_id = ?", (old,))
    new = add(
        conn, "-500.00", description="SKLEP X inna", day="2026-09-11", category_id=ELECTRONICS
    )
    conn.execute("INSERT INTO txn_invoice VALUES (?, ?, 'chosen')", (new, invoice_id))
    return new


def test_propose_drops_proposal_of_detached_invoice(conn: sqlite3.Connection) -> None:
    one(conn)
    conn.execute("DELETE FROM txn_invoice")
    assert warranty.propose(conn) == 0
    assert warranty.listing(conn) == []


def test_propose_moves_proposal_to_new_payment(conn: sqlite3.Connection) -> None:
    invoice_id = inv(conn)
    old = bought(conn, invoice_id)
    warranty.propose(conn)
    new = _relink(conn, old, invoice_id)
    assert warranty.propose(conn) == 1
    (w,) = warranty.listing(conn)
    assert (w.txn_id, w.bought_on) == (new, date(2026, 9, 11))


@pytest.mark.parametrize("category", [OTHER, None])
def test_propose_drops_proposal_after_category_change(
    conn: sqlite3.Connection, category: int | None
) -> None:
    one(conn)
    conn.execute("UPDATE txn SET category_id = ?", (category,))
    assert warranty.propose(conn) == 0
    assert warranty.listing(conn) == []


def test_propose_follows_split(conn: sqlite3.Connection) -> None:
    txn_id = bought(conn, inv(conn), category=OTHER)
    conn.executemany(
        "INSERT INTO txn_split VALUES (?, ?, ?, ?, 'manual')",
        [(txn_id, 0, OTHER, "-300.00"), (txn_id, 1, HOME, "-200.00")],
    )
    warranty.propose(conn)
    (before,) = warranty.listing(conn)
    assert warranty.propose(conn) == 0
    assert warranty.listing(conn) == [before]
    conn.execute("DELETE FROM txn_split")
    assert warranty.propose(conn) == 0
    assert warranty.listing(conn) == []


def test_propose_drops_proposal_of_invoice_now_in_foreign_currency(
    conn: sqlite3.Connection,
) -> None:
    one(conn)
    conn.execute("UPDATE invoice SET currency = 'EUR'")
    assert warranty.propose(conn) == 0
    assert warranty.listing(conn) == []


def test_propose_keeps_still_valid_proposal_untouched(conn: sqlite3.Connection) -> None:
    bought(conn, inv(conn, items=(("Monitor", "250.00"), ("Laptop", "250.00"))))
    warranty.propose(conn)
    before = warranty.listing(conn)
    changes = conn.total_changes
    assert warranty.propose(conn) == 0
    assert (warranty.listing(conn), conn.total_changes) == (before, changes)


def test_propose_keeps_active_and_rejected_of_stale_pairs(conn: sqlite3.Connection) -> None:
    bought(conn, inv(conn, items=(("Monitor", "250.00"), ("Laptop", "250.00"))))
    warranty.propose(conn)
    first, second = warranty.listing(conn)
    warranty.accept(conn, first.id)
    warranty.reject(conn, second.id)
    conn.execute("UPDATE txn SET category_id = ?", (OTHER,))
    conn.execute("DELETE FROM txn_invoice")
    assert warranty.propose(conn) == 0
    rows = conn.execute("SELECT status FROM warranty ORDER BY id")
    assert [r[0] for r in rows] == ["active", "rejected"]


# --- accept / reject ------------------------------------------------------------------------


def test_accept_default_months_and_edit(conn: sqlite3.Connection) -> None:
    found = one(conn)
    warranty.accept(conn, found)
    (w,) = warranty.listing(conn)
    assert (w.status, w.months, w.ends_on) == ("active", 24, date(2028, 9, 10))
    warranty.accept(conn, found, 12)
    (w,) = warranty.listing(conn)
    assert (w.status, w.months, w.ends_on) == ("active", 12, date(2027, 9, 10))


def test_accept_clips_to_month_end(conn: sqlite3.Connection) -> None:
    found = one(conn, "2026-01-31")
    warranty.accept(conn, found, 1)
    assert warranty.listing(conn)[0].ends_on == date(2026, 2, 28)


@pytest.mark.parametrize("months", [1, 240])
def test_accept_months_bounds(conn: sqlite3.Connection, months: int) -> None:
    found = one(conn)
    warranty.accept(conn, found, months)
    assert warranty.listing(conn)[0].months == months


@pytest.mark.parametrize("months", [0, -1, 241])
def test_accept_months_out_of_range(conn: sqlite3.Connection, months: int) -> None:
    found = one(conn)
    with pytest.raises(warranty.WarrantyError):
        warranty.accept(conn, found, months)
    assert warranty.listing(conn)[0].status == "proposed"


def test_accept_and_reject_unknown_or_rejected(conn: sqlite3.Connection) -> None:
    found = one(conn)
    warranty.reject(conn, found)
    assert warranty.listing(conn) == []
    for call in (warranty.accept, warranty.reject):
        with pytest.raises(warranty.WarrantyError):
            call(conn, found + 1)
    with pytest.raises(warranty.WarrantyError):
        warranty.accept(conn, found)


# --- ending ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("today", "found"),
    [
        (date(2026, 10, 9), True),  # ostatni dzień
        (date(2026, 10, 10), False),  # po końcu
        (date(2026, 9, 9), True),  # dokładnie 30 dni przed
        (date(2026, 9, 8), False),
    ],
)
def test_ending_bounds(conn: sqlite3.Connection, today: date, found: bool) -> None:
    wid = one(conn, "2026-09-09")
    warranty.accept(conn, wid, 1)  # koniec 2026-10-09
    assert [w.id for w in warranty.ending(conn, today)] == ([wid] if found else [])


def test_ending_only_active_sorted_by_end(conn: sqlite3.Connection) -> None:
    for number, day in (("A/1", "2026-09-20"), ("A/2", "2026-09-05"), ("A/3", "2026-09-06")):
        bought(conn, inv(conn, number), day=day)
    warranty.propose(conn)
    by_day = {w.bought_on: w.id for w in warranty.listing(conn)}
    warranty.accept(conn, by_day[date(2026, 9, 20)], 1)
    warranty.accept(conn, by_day[date(2026, 9, 5)], 1)
    got = warranty.ending(conn, date(2026, 10, 1))
    assert [w.ends_on for w in got] == [date(2026, 10, 5), date(2026, 10, 20)]
    assert [w.ends_on for w in warranty.ending(conn, date(2026, 10, 1), days=4)] == [
        date(2026, 10, 5)
    ]


# --- korekty (M40 E3) -----------------------------------------------------------------------


def test_propose_skips_linked_correction(conn: sqlite3.Connection) -> None:
    bought(conn, inv(conn, kind="korekta"))
    assert warranty.propose(conn) == 0
    assert warranty.listing(conn) == []


def test_propose_drops_proposal_when_invoice_becomes_correction(
    conn: sqlite3.Connection,
) -> None:
    bought(conn, inv(conn))
    assert warranty.propose(conn) == 1
    inv(conn, kind="korekta")
    warranty.propose(conn)
    assert warranty.listing(conn) == []


# --- Service.link_extras --------------------------------------------------------------------


def _account(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO account (id, kind, currency, created_at) "
        "VALUES (1, 'current', 'PLN', '2026-09-01T00:00:00+00:00')"
    )


def test_link_extras_proposes(service: Service) -> None:
    _account(service.conn)
    bought(service.conn, inv(service.conn))
    service.link_extras()
    assert len(warranty.listing(service.conn)) == 1


def test_link_extras_expects_refund_from_correction(
    service: Service, caplog: pytest.LogCaptureFixture
) -> None:
    _account(service.conn)
    inv(service.conn, "KOR/TEST/1/26", kind="korekta")
    service.now = lambda: datetime(2026, 9, 15, tzinfo=UTC)  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO):
        service.link_extras()
    (found,) = refunds.listing(service.conn)
    assert (found.source, found.due_on) == ("correction", date(2026, 9, 29))
    assert "z korekt: 1" in caplog.text


def test_link_extras_error_is_only_logged(
    service: Service, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(conn: sqlite3.Connection) -> int:
        raise RuntimeError("test")

    monkeypatch.setattr(warranty, "propose", boom)
    with caplog.at_level(logging.ERROR):
        service.link_extras()
    assert "gwarancji i zwrotów" in caplog.text
    assert not service.conn.in_transaction


def test_load_invoices_links_extras(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(service, "link_extras", lambda: calls.append(1))
    service.load_invoices()
    assert calls == [1]
