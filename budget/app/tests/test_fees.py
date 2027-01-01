"""Opłaty bankowe w Wydatkach (M39 E4): `spending.fees` i karta na `/spending`."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from datetime import date, datetime
from decimal import Decimal

import httpx
import pytest

from budget import spending
from budget.categorize import engine
from budget.service import Service
from budget.split import save as save_split
from budget.storage.db import now_iso

from .test_categorize_engine import add, conn, sid
from .test_web import _client, service

__all__ = ["conn", "service"]


def _budget_out(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE account SET include_in_budget = 0 WHERE id = 2")


def test_total_and_order(conn: sqlite3.Connection) -> None:
    add(conn, "-12.50", "fee", "OPLATA ZA KARTE", day="2026-01-10")
    add(conn, "-3.00", "fee", "PROWIZJA PRZELEW", day="2026-03-01")
    add(conn, "-7.00", "fee", "OPLATA ZA KONTO", day="2026-03-01")
    f = spending.fees(conn, 2026, date(2026, 12, 5))
    assert f.total == Decimal("22.50")
    assert f.through == date(2026, 12, 5)
    assert [(i.day, i.label, i.amount) for i in f.items] == [
        (date(2026, 3, 1), "OPLATA ZA KONTO", Decimal("7.00")),
        (date(2026, 3, 1), "PROWIZJA PRZELEW", Decimal("3.00")),
        (date(2026, 1, 10), "OPLATA ZA KARTE", Decimal("12.50")),
    ]


def test_refund_reduces_total(conn: sqlite3.Connection) -> None:
    add(conn, "-10.00", "fee", "OPLATA ZA KARTE", day="2026-02-01")
    add(conn, "4.00", "fee", "ZWROT OPLATY", day="2026-02-02")
    f = spending.fees(conn, 2026, date(2026, 12, 5))
    assert f.total == Decimal("6.00")
    assert f.items[0].amount == Decimal("-4.00")


def test_other_kinds_currency_transfer_and_account_are_skipped(conn: sqlite3.Connection) -> None:
    _budget_out(conn)
    add(conn, "-9.00", "card", "ZAKUP SKLEP", day="2026-02-01")
    add(conn, "-9.00", "fee", "OPLATA EUR", day="2026-02-02", currency="EUR")
    add(conn, "-9.00", "fee", "OPLATA PRZELEW", day="2026-02-03", transfer_group="t1")
    add(conn, "-9.00", "fee", "OPLATA KONTO 2", day="2026-02-04", account=2)
    add(conn, "-9.00", "fee", "OPLATA NIEKSIEGOWANA", day="2026-02-05", status="PDNG")
    add(conn, "-2.00", "fee", "OPLATA OK", day="2026-02-06")
    f = spending.fees(conn, 2026, date(2026, 12, 5))
    assert f.total == Decimal("2.00")
    assert [i.label for i in f.items] == ["OPLATA OK"]


def test_previous_year_cut_to_same_day(conn: sqlite3.Connection) -> None:
    add(conn, "-5.00", "fee", "OPLATA A", day="2025-03-15")
    add(conn, "-8.00", "fee", "OPLATA B", day="2025-03-16")
    add(conn, "-1.00", "fee", "OPLATA C", day="2026-03-15")
    f = spending.fees(conn, 2026, date(2026, 3, 15))
    assert f.total == Decimal("1.00")
    assert f.prev_total == Decimal("5.00")
    assert f.history_since == date(2025, 3, 15)  # pierwsza transakcja w trakcie roku poprzedniego


def test_past_year_full_vs_full(conn: sqlite3.Connection) -> None:
    add(conn, "-20.00", "fee", "OPLATA 2025", day="2025-12-31")
    add(conn, "-30.00", "fee", "OPLATA 2024", day="2024-01-02")
    add(conn, "-40.00", "fee", "OPLATA 2026", day="2026-06-01")
    f = spending.fees(conn, 2025, date(2026, 12, 5))
    assert f.through == date(2025, 12, 31)
    assert f.total == Decimal("20.00")
    assert f.prev_total == Decimal("30.00")
    assert f.history_since is None  # kilka dni bez transakcji od 1.01 to pełny rok


def test_leap_day_previous_year_ends_feb_28(conn: sqlite3.Connection) -> None:
    add(conn, "-6.00", "fee", "OPLATA 28.02", day="2023-02-28")
    add(conn, "-9.00", "fee", "OPLATA 01.03", day="2023-03-01")
    add(conn, "-1.00", "fee", "OPLATA 2024", day="2024-02-29")
    f = spending.fees(conn, 2024, date(2024, 2, 29))
    assert f.total == Decimal("1.00")
    assert f.prev_total == Decimal("6.00")
    assert f.history_since == date(2023, 2, 28)


def test_no_history_gives_no_comparison(conn: sqlite3.Connection) -> None:
    f = spending.fees(conn, 2026, date(2026, 12, 5))
    assert f.total == Decimal(0)
    assert f.items == []
    assert f.prev_total is None
    assert f.history_since is None


def test_history_after_previous_period(conn: sqlite3.Connection) -> None:
    add(conn, "-3.00", "fee", "OPLATA 2026", day="2026-06-01")
    f = spending.fees(conn, 2026, date(2026, 12, 5))
    assert f.total == Decimal("3.00")
    assert f.prev_total is None
    assert f.history_since is None


def test_history_starts_mid_previous_year(conn: sqlite3.Connection) -> None:
    add(conn, "-4.00", "fee", "OPLATA 2025", day="2025-07-01")
    add(conn, "-2.00", "fee", "OPLATA 2026", day="2026-02-01")
    f = spending.fees(conn, 2026, date(2026, 12, 5))
    assert f.prev_total == Decimal("4.00")
    assert f.history_since == date(2025, 7, 1)


def test_split_transaction_counts_once(conn: sqlite3.Connection) -> None:
    t = add(conn, "-100.00", "fee", "OPLATA ZBIORCZA", day="2026-02-01")
    engine.recategorize(conn)
    save_split(
        conn,
        t,
        [(sid(conn, "drogeria"), Decimal("-60")), (sid(conn, "spozywcze"), Decimal("-40"))],
    )
    f = spending.fees(conn, 2026, date(2026, 12, 5))
    assert f.total == Decimal("100.00")
    assert len(f.items) == 1


def test_label_fallbacks(conn: sqlite3.Connection) -> None:
    add(conn, "-1.00", "fee", "", "KONTRAHENT X", day="2026-02-01")
    add(conn, "-1.00", "fee", "", None, day="2026-02-02")
    add(conn, "-1.00", "fee", "OPIS Y", "KONTRAHENT Z", day="2026-02-03", merchant="Sklep W")
    f = spending.fees(conn, 2026, date(2026, 12, 5))
    assert [i.label for i in f.items] == ["Sklep W", "bez nazwy", "KONTRAHENT X"]


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(service) as c:
        yield c


def _account(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO account (id, kind, currency, display_name, created_at) "
        "VALUES (1, 'current', 'PLN', 'Rachunek', ?)",
        (now_iso(),),
    )


async def test_spending_page_fee_card(client: httpx.AsyncClient, service: Service) -> None:
    year = date.today().year
    page = (await client.get("/spending")).text
    assert f"Opłaty bankowe {year}" in page and f"brak opłat w {year}" in page
    assert "lista opłat" not in page
    _account(service.conn)
    add(service.conn, "-12.50", "fee", "OPLATA ZA KARTE", day=f"{year}-01-01")
    page = (await client.get("/spending")).text
    assert f"Opłaty bankowe {year}" in page
    assert "12,50" in page and "lista opłat (1)" in page
    assert "OPLATA ZA KARTE" in page
    assert "brak opłat" not in page


def test_waived_fee_is_not_listed(conn: sqlite3.Connection) -> None:
    add(conn, "0.00", "fee", "OPLATA ZWOLNIONA", day="2026-03-01")
    add(conn, "-5.00", "fee", "OPLATA ZA KARTE", day="2026-03-02")
    f = spending.fees(conn, 2026, date(2026, 9, 20))
    assert [i.amount for i in f.items] == [Decimal("5.00")]


@pytest.mark.parametrize(("first_day", "has_delta"), [("01-01", True), ("07-01", False)])
async def test_page_delta_only_with_full_previous_year(
    client: httpx.AsyncClient,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    first_day: str,
    has_delta: bool,
) -> None:
    # Przypięty grudzień: porównywany okres musi obejmować historię od 07-01
    now = datetime.now(service.tz).replace(month=12, day=15)
    monkeypatch.setattr(service, "now", lambda: now)
    prev = date.today().year - 1
    _account(service.conn)
    add(service.conn, "-4.00", "fee", "OPLATA STARA", day=f"{prev}-{first_day}")
    add(service.conn, "-2.00", "fee", "OPLATA NOWA", day=f"{prev + 1}-01-01")
    page = (await client.get("/spending")).text
    card = page.split('id="fees"')[1].split("</section>")[0]
    assert f"w tym samym okresie {prev}" in card
    assert ('class="delta' in card) is has_delta


def test_old_excluded_rows_do_not_count_as_history(conn: sqlite3.Connection) -> None:
    _budget_out(conn)
    add(conn, "-9.00", "card", "ZAKUP", day="2024-01-01", account=2)
    add(conn, "-9.00", "card", "PRZELEW", day="2024-01-01", transfer_group="t1")
    add(conn, "-3.00", "fee", "OPLATA 2026", day="2026-06-01")
    f = spending.fees(conn, 2026, date(2026, 12, 5))
    assert f.prev_total is None


def test_foreign_currency_fees_are_counted_aside(conn: sqlite3.Connection) -> None:
    add(conn, "-9.00", "fee", "OPLATA EUR", day="2026-02-02", currency="EUR")
    f = spending.fees(conn, 2026, date(2026, 12, 5))
    assert (f.total, f.other_currency) == (Decimal(0), 1)
