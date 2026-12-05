"""Alerty dzwonka o wydatkach (M39 E1): duży wydatek, podwójne obciążenie, opłata bankowa."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import count

import httpx
import pytest

from budget import alerts, inbox, money, summary
from budget.categorize.rules import TextCondition
from budget.recurring import series as S
from budget.recurring.series import Conditions
from budget.service import Service
from budget.snapshot import Snapshot
from budget.storage import db
from budget.storage.db import now_iso

from .test_categorize_engine import add, conn, sid
from .test_web import service
from .test_web_recurring import client

__all__ = ["client", "conn", "service"]

TODAY = date(2026, 10, 20)
_fp = count()


@pytest.fixture(autouse=True)
def _since(conn: sqlite3.Connection) -> Iterator[None]:
    """Włączenie alertów przed wszystkimi testami (chyba że test ustawia inaczej)."""
    db.kv_set(conn, alerts.SINCE_KEY, "2026-01-01")
    yield


def _txn(
    conn: sqlite3.Connection,
    amount: str,
    day: str,
    merchant: str = "Sklep Testowy",
    kind: str = "card",
    **extra: object,
) -> int:
    return add(
        conn,
        amount,
        kind,
        merchant,
        day=day,
        merchant=merchant,
        fingerprint=f"alert-{next(_fp)}",
        **extra,
    )


def _find(conn: sqlite3.Connection) -> list[alerts.Alert]:
    return alerts.find(Snapshot(conn), TODAY)


def _history(conn: sqlite3.Connection, amounts: list[str], merchant: str = "Sklep Testowy") -> None:
    for i, amount in enumerate(amounts):
        _txn(conn, amount, f"2026-03-{i + 1:02}", merchant)


def test_first_call_starts_clock_and_ignores_older(conn: sqlite3.Connection) -> None:
    db.kv_set(conn, alerts.SINCE_KEY, None)
    _txn(conn, "-900.00", "2026-10-19")

    assert _find(conn) == []
    assert db.kv_get(conn, alerts.SINCE_KEY) == TODAY.isoformat()
    assert alerts.since(conn, TODAY) == TODAY


def test_window_is_fourteen_days(conn: sqlite3.Connection) -> None:
    _txn(conn, "-900.00", "2026-10-07")  # 13 dni temu — tak
    _txn(conn, "-901.00", "2026-10-06")  # 14 dni temu — nie

    found = _find(conn)

    assert [a.txn.amount for a in found] == [Decimal("-900.00")]


def test_minimum_amount(conn: sqlite3.Connection) -> None:
    _txn(conn, "-499.00", "2026-10-10")
    _txn(conn, "-500.00", "2026-10-11", "Sklep Drugi")

    (alert,) = _find(conn)

    assert alert.kind == "large"
    assert alert.txn.amount == Decimal("-500.00")
    assert alert.usual is None


def test_merchant_baseline_p95(conn: sqlite3.Connection) -> None:
    _history(conn, ["-500.00"] * 5)
    _txn(conn, "-500.00", "2026-10-10")  # równa p95 — nie
    _txn(conn, "-501.00", "2026-10-11")  # większa — tak

    (alert,) = _find(conn)

    assert alert.txn.amount == Decimal("-501.00")
    assert alert.usual == Decimal("500.00")


def test_category_baseline_when_merchant_has_few(conn: sqlite3.Connection) -> None:
    cat = sid(conn, "prezenty")
    for i in range(10):
        _txn(conn, "-1000.00", f"2026-03-{i + 1:02}", f"Sklep {i}", category_id=cat)
    _txn(conn, "-1001.00", "2026-10-10", "Sklep Nowy", category_id=cat)

    (alert,) = _find(conn)

    assert alert.usual == Decimal("1000.00")


def test_category_needs_ten_entries(conn: sqlite3.Connection) -> None:
    cat = sid(conn, "prezenty")
    for i in range(9):
        _txn(conn, "-1000.00", f"2026-03-{i + 1:02}", f"Sklep {i}", category_id=cat)
    _txn(conn, "-1001.00", "2026-10-10", "Sklep Nowy", category_id=cat)

    (alert,) = _find(conn)

    assert alert.usual is None


def test_history_older_than_a_year_is_ignored(conn: sqlite3.Connection) -> None:
    for i in range(5):
        _txn(conn, "-800.00", f"2025-09-{i + 1:02}")
    _txn(conn, "-900.00", "2026-10-10")

    (alert,) = _find(conn)

    assert alert.usual is None


def test_series_member_and_loan_are_not_alerts(conn: sqlite3.Connection) -> None:
    _txn(conn, "-600.00", "2026-10-18", "Abonament Testowy")
    S.insert(
        conn,
        name="Abonament Testowy",
        direction="out",
        cadence="M",
        conditions=Conditions(
            text=(TextCondition("merchant", "equals", "Abonament"),), direction="out"
        ),
        expected=Decimal("600"),
        tolerance=Decimal("5"),
        anchor_day=18,
        status="active",
        origin="manual",
        key=None,
    )
    _txn(conn, "-1200.00", "2026-10-10", "Rata Testowa", kind="loan")

    assert _find(conn) == []


def test_double_same_day_and_next_day(conn: sqlite3.Connection) -> None:
    _txn(conn, "-30.00", "2026-10-10")
    second = _txn(conn, "-30.00", "2026-10-10")
    _txn(conn, "-40.00", "2026-10-09", "Sklep Drugi")
    next_day = _txn(conn, "-40.00", "2026-10-10", "Sklep Drugi")

    found = {(a.txn.id, a.other_day) for a in _find(conn) if a.kind == "double"}

    assert found == {(second, date(2026, 10, 10)), (next_day, date(2026, 10, 9))}


def test_double_two_days_apart_is_not_alert(conn: sqlite3.Connection) -> None:
    _txn(conn, "-30.00", "2026-10-08")
    _txn(conn, "-30.00", "2026-10-10")

    assert [a for a in _find(conn) if a.kind == "double"] == []


def test_double_other_account_or_amount_is_not_alert(conn: sqlite3.Connection) -> None:
    _txn(conn, "-30.00", "2026-10-10", account=1)
    _txn(conn, "-30.00", "2026-10-10", account=2)  # inne konto
    _txn(conn, "-31.00", "2026-10-10", "Sklep Drugi")  # inna kwota
    _txn(conn, "-31.00", "2026-10-10", "Sklep Drugi", account=2)

    assert [a for a in _find(conn) if a.kind == "double"] == []


def test_double_below_twenty_and_cash_are_not_alerts(conn: sqlite3.Connection) -> None:
    _txn(conn, "-19.99", "2026-10-10", "Sklep Drugi")
    _txn(conn, "-19.99", "2026-10-10", "Sklep Drugi")
    _txn(conn, "-50.00", "2026-10-10", "Bankomat Testowy", kind="cash")
    _txn(conn, "-50.00", "2026-10-10", "Bankomat Testowy", kind="cash")

    assert [a for a in _find(conn) if a.kind == "double"] == []


def test_fee_gives_only_fee_card(conn: sqlite3.Connection) -> None:
    fee = _txn(conn, "-4.99", "2026-10-10", "Bank Testowy", kind="fee")

    (alert,) = _find(conn)

    assert (alert.kind, alert.txn.id) == ("fee", fee)


def test_income_gives_nothing(conn: sqlite3.Connection) -> None:
    _txn(conn, "1000.00", "2026-10-10", "Wpływ Testowy")

    assert _find(conn) == []


def test_empty_fresh_returns_early(conn: sqlite3.Connection) -> None:
    _txn(conn, "-900.00", "2026-01-10")

    assert _find(conn) == []


NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)


def _cards(conn: sqlite3.Connection) -> list[inbox.Item]:
    return inbox.spend_alerts(conn, inbox.Context(NOW, Snapshot(conn)), inbox.BalanceMemo())


def test_large_card_without_history(conn: sqlite3.Connection) -> None:
    txn = _txn(conn, "-900.00", "2026-10-19")

    (card,) = _cards(conn)

    assert card.kind == f"alert_large:{txn}"
    assert card.title == f"Duży wydatek: Sklep Testowy, {money.pl(900, 'PLN')} (19.10)"
    assert (
        card.detail == f"Powyżej progu {summary.zl(Decimal(500))}; za mało historii do porównania."
    )
    assert (card.severity, card.count) == ("warn", 1)
    assert (
        card.link == "/transactions?account=1&date_from=2026-10-19&date_to=2026-10-19&direction=out"
    )


def test_large_card_with_usual(conn: sqlite3.Connection) -> None:
    _history(conn, ["-500.00"] * 5)
    _txn(conn, "-501.00", "2026-10-11")

    (card,) = [c for c in _cards(conn) if c.kind.startswith("alert_large")]

    assert card.detail == f"Zwykle do {summary.zl(Decimal(500))} (95% wcześniejszych płatności)."


def test_double_card_links_both_days(conn: sqlite3.Connection) -> None:
    _txn(conn, "-30.00", "2026-10-09")
    second = _txn(conn, "-30.00", "2026-10-10")

    (card,) = [c for c in _cards(conn) if c.kind.startswith("alert_double")]

    assert card.kind == f"alert_double:{second}"
    assert (
        card.title == f"Możliwe podwójne obciążenie: Sklep Testowy, {money.pl(30, 'PLN')} (10.10)"
    )
    assert card.detail == "Ta sama kwota z tego samego konta także 09.10."
    assert (
        card.link == "/transactions?account=1&date_from=2026-10-09&date_to=2026-10-10&direction=out"
    )


def test_fee_card(conn: sqlite3.Connection) -> None:
    txn = _txn(conn, "-4.99", "2026-10-10", "Bank Testowy", kind="fee")

    (card,) = _cards(conn)

    assert card.kind == f"alert_fee:{txn}"
    assert card.title == f"Nowa opłata bankowa: {money.pl(4.99, 'PLN')} (10.10)"
    assert (card.severity, card.detail) == ("info", "Bank Testowy")


def test_identical_cards_have_distinct_keys(conn: sqlite3.Connection) -> None:
    _txn(conn, "-900.00", "2026-10-19")
    _txn(conn, "-900.00", "2026-10-19")

    cards = _cards(conn)

    assert len(cards) == 3  # dwa duże wydatki i ich podwójne obciążenie
    assert len({c.key for c in cards}) == 3


def test_deleted_card_does_not_return(conn: sqlite3.Connection) -> None:
    _txn(conn, "-900.00", "2026-10-19")
    (card,) = _cards(conn)

    inbox.delete(conn, card.key)

    assert inbox.visible(conn, _cards(conn)) == []


@pytest.fixture
def _panel_account(service: Service) -> sqlite3.Connection:
    service.conn.execute(
        "INSERT INTO account (id, kind, currency, display_name, created_at) "
        "VALUES (1, 'current', 'PLN', 'Rachunek', ?)",
        (now_iso(),),
    )
    db.kv_set(service.conn, alerts.SINCE_KEY, "2026-01-01")
    return service.conn


async def test_alert_min_form(
    client: httpx.AsyncClient, service: Service, _panel_account: sqlite3.Connection
) -> None:
    page = (await client.get("/inbox")).text

    assert 'action="' in page and "/inbox/alert-min" in page
    assert 'name="value"' in page and 'value="500"' in page
    assert "Alert dużego wydatku od (zł)" in page


async def test_alert_min_saves_and_changes_result(
    client: httpx.AsyncClient, service: Service, _panel_account: sqlite3.Connection
) -> None:
    conn = service.conn
    _txn(conn, "-450.00", "2026-10-19")
    assert _cards(conn) == []

    await client.post("/inbox/alert-min", data={"value": "400"})

    assert alerts.min_amount(conn) == 400
    assert any(c.kind.startswith("alert_large") for c in _cards(conn))


async def test_alert_min_rejects_zero(
    client: httpx.AsyncClient, service: Service, _panel_account: sqlite3.Connection
) -> None:
    r = await client.post("/inbox/alert-min", data={"value": "0"})

    assert r.status_code == 422
    assert alerts.min_amount(service.conn) == alerts.DEFAULT_MIN
