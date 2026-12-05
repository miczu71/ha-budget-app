"""Oczekiwane zwroty (M40 E1): zgłoszenie, dopasowanie wpływu, terminy."""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal

import pytest

from budget import refunds

from .test_categorize_engine import add, conn

__all__ = ["conn"]

TODAY = date(2026, 9, 15)
SHOP = "Sklep Alfa"


def spend(
    conn: sqlite3.Connection,
    amount: str = "-100.00",
    *,
    day: str = "2026-09-10",
    merchant: str | None = SHOP,
    **extra: object,
) -> int:
    return add(conn, amount, description=f"zakup {merchant}", day=day, merchant=merchant, **extra)


def income(
    conn: sqlite3.Connection,
    amount: str = "100.00",
    *,
    day: str = "2026-09-20",
    merchant: str | None = SHOP,
    **extra: object,
) -> int:
    return add(
        conn,
        amount,
        "card_refund",
        description=f"zwrot {merchant}",
        day=day,
        merchant=merchant,
        **extra,
    )


def expect(
    conn: sqlite3.Connection,
    txn_id: int,
    amount: str | None = None,
    due: date | None = None,
) -> int:
    return refunds.expect(conn, txn_id, Decimal(amount) if amount else None, TODAY, due)


def only(conn: sqlite3.Connection) -> refunds.Refund:
    (found,) = refunds.listing(conn)
    return found


# --- expect ---------------------------------------------------------------------------------


def test_expect_defaults(conn: sqlite3.Connection) -> None:
    txn_id = spend(conn)
    refund_id = expect(conn, txn_id)
    assert only(conn) == refunds.Refund(
        id=refund_id,
        txn_id=txn_id,
        invoice_id=None,
        seller=SHOP,
        amount=Decimal("100.00"),
        currency="PLN",
        bought_on=date(2026, 9, 10),
        created_on=TODAY,
        due_on=date(2026, 9, 29),
        source="manual",
        status="open",
        matched_txn_id=None,
    )


def test_expect_partial_amount_and_due_today(conn: sqlite3.Connection) -> None:
    expect(conn, spend(conn), "40.50", TODAY)
    assert (only(conn).amount, only(conn).due_on) == (Decimal("40.50"), TODAY)


@pytest.mark.parametrize("amount", ["0", "-1.00", "100.01", "0.001", "NaN"])
def test_expect_bad_amount(conn: sqlite3.Connection, amount: str) -> None:
    txn_id = spend(conn)
    with pytest.raises(refunds.RefundError):
        refunds.expect(conn, txn_id, Decimal(amount), TODAY)
    assert refunds.listing(conn) == []


def test_expect_due_in_past(conn: sqlite3.Connection) -> None:
    with pytest.raises(refunds.RefundError):
        expect(conn, spend(conn), due=date(2026, 9, 14))


@pytest.mark.parametrize(
    ("amount", "extra"),
    [("-100.00", {"status": "PDNG"}), ("-100.00", {"transfer_group": "g1"}), ("100.00", {})],
)
def test_expect_needs_booked_expense(
    conn: sqlite3.Connection, amount: str, extra: dict[str, object]
) -> None:
    with pytest.raises(refunds.RefundError):
        expect(conn, spend(conn, amount, **extra))


def test_expect_unknown_transaction(conn: sqlite3.Connection) -> None:
    with pytest.raises(refunds.RefundError):
        expect(conn, 999)


def test_expect_second_open_rejected_until_closed(conn: sqlite3.Connection) -> None:
    txn_id = spend(conn)
    first = expect(conn, txn_id, "10.00")
    with pytest.raises(refunds.RefundError):
        expect(conn, txn_id, "20.00")
    refunds.close(conn, first)
    expect(conn, txn_id, "20.00")
    assert [r.status for r in refunds.listing(conn)] == ["open", "closed"]


def test_database_allows_one_open_per_transaction(conn: sqlite3.Connection) -> None:
    expect(conn, spend(conn))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO refund_expect (txn_id, amount, currency, created_on, due_on, source, "
            "status) SELECT txn_id, amount, currency, created_on, due_on, source, status "
            "FROM refund_expect"
        )


def test_close_unknown(conn: sqlite3.Connection) -> None:
    with pytest.raises(refunds.RefundError):
        refunds.close(conn, 999)


# --- match ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "found"),
    [("100.00", 1), ("101.00", 1), ("99.00", 1), ("101.01", 0), ("98.99", 0)],
)
def test_match_amount_tolerance(conn: sqlite3.Connection, amount: str, found: int) -> None:
    expect(conn, spend(conn))
    income_id = income(conn, amount)
    assert refunds.match(conn) == found
    got = only(conn)
    assert (got.status, got.matched_txn_id) == (("matched", income_id) if found else ("open", None))


@pytest.mark.parametrize(
    ("merchant", "found"),
    [
        ("SKLEP ALFA Miasto A", 1),  # pierwsze nieogólne słowo ≥ 3
        ("Álfa", 1),
        ("PPHU Alfa sp. z o.o.", 1),
        ("Sklep Beta", 0),
        ("X Alfik", 0),
        (None, 0),
    ],
)
def test_match_seller(conn: sqlite3.Connection, merchant: str | None, found: int) -> None:
    expect(conn, spend(conn))
    income(conn, merchant=merchant)
    assert refunds.match(conn) == found


@pytest.mark.parametrize(
    ("bought_at", "returned_by"),
    [
        ("PPHU Alfa", "PPHU Beta"),
        ("FHU Alfa", "FHU Beta"),
        ("Firma Handlowa Alfa", "Firma Handlowa Beta"),
        ("Sklep X", "Sklep Y"),
        ("SPZOO ZOO Alfa", "SPZOO ZOO Beta"),
        ("FHU Alfa", "FHU Beta"),
    ],
)
def test_match_ignores_generic_words(
    conn: sqlite3.Connection, bought_at: str, returned_by: str
) -> None:
    expect(conn, spend(conn, merchant=bought_at))
    income(conn, merchant=returned_by)
    assert refunds.match(conn) == 0


def test_match_only_generic_words_never_match(conn: sqlite3.Connection) -> None:
    expect(conn, spend(conn, merchant="PPHU Sklep"))
    income(conn, merchant="PPHU Sklep")
    assert refunds.match(conn) == 0


def test_match_short_words_never_match(conn: sqlite3.Connection) -> None:
    expect(conn, spend(conn, merchant="AB 12"))
    income(conn, merchant="AB 12")
    assert refunds.match(conn) == 0


@pytest.mark.parametrize(
    ("day", "found"),
    [
        ("2026-09-09", 0),  # przed zakupem
        ("2026-09-10", 1),
        ("2026-10-29", 1),  # termin 29.09 + 30
        ("2026-10-30", 0),
    ],
)
def test_match_date_window(conn: sqlite3.Connection, day: str, found: int) -> None:
    expect(conn, spend(conn))
    income(conn, day=day)
    assert refunds.match(conn) == found


@pytest.mark.parametrize(("day", "found"), [("2026-09-14", 0), ("2026-09-15", 1)])
def test_match_without_purchase_day_starts_at_creation(
    conn: sqlite3.Connection, day: str, found: int
) -> None:
    conn.execute(
        "INSERT INTO refund_expect (seller, amount, currency, created_on, due_on, source, status) "
        "VALUES (?, '100.00', 'PLN', '2026-09-15', '2026-09-29', 'correction', 'open')",
        (SHOP,),
    )
    income(conn, day=day)
    assert refunds.match(conn) == found


@pytest.mark.parametrize(
    "extra",
    [{"transfer_group": "g1"}, {"status": "PDNG"}, {"currency": "EUR"}],
)
def test_match_skips_ineligible(conn: sqlite3.Connection, extra: dict[str, str]) -> None:
    expect(conn, spend(conn))
    add(conn, "100.00", **{"day": "2026-09-20", "merchant": SHOP, **extra})  # type: ignore[arg-type]
    assert refunds.match(conn) == 0


def test_match_one_inflow_closes_one(conn: sqlite3.Connection) -> None:
    later = expect(conn, spend(conn, day="2026-09-09"), due=date(2026, 10, 5))
    sooner = expect(conn, spend(conn), due=date(2026, 9, 25))
    income_id = income(conn)
    assert refunds.match(conn) == 1
    assert refunds.match(conn) == 0
    got = {r.id: (r.status, r.matched_txn_id) for r in refunds.listing(conn)}
    assert got == {sooner: ("matched", income_id), later: ("open", None)}


def test_match_earliest_candidate_first(conn: sqlite3.Connection) -> None:
    expect(conn, spend(conn))
    income(conn, day="2026-09-22")
    early = income(conn, "100.50", day="2026-09-18")
    income(conn, "99.50", day="2026-09-18")
    assert refunds.match(conn) == 1
    assert only(conn).matched_txn_id == early


def test_match_skips_closed(conn: sqlite3.Connection) -> None:
    refunds.close(conn, expect(conn, spend(conn)))
    income(conn)
    assert refunds.match(conn) == 0


# --- overdue / listing ----------------------------------------------------------------------


def test_overdue_after_due_day_only(conn: sqlite3.Connection) -> None:
    refund_id = expect(conn, spend(conn), due=date(2026, 9, 20))
    assert refunds.overdue(conn, date(2026, 9, 20)) == []
    assert [r.id for r in refunds.overdue(conn, date(2026, 9, 21))] == [refund_id]
    refunds.close(conn, refund_id)
    assert refunds.overdue(conn, date(2026, 9, 21)) == []


def test_listing_open_first(conn: sqlite3.Connection) -> None:
    closed = expect(conn, spend(conn), due=date(2026, 9, 16))
    refunds.close(conn, closed)
    opened = expect(conn, spend(conn, day="2026-09-11"), due=date(2026, 9, 30))
    assert [r.id for r in refunds.listing(conn)] == [opened, closed]
