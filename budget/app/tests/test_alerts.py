"""Alerty dzwonka o wydatkach (M39 E1): duży wydatek, podwójne obciążenie, opłata bankowa."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import count
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from budget import alerts, inbox, money, summary
from budget.categorize.rules import TextCondition
from budget.ha_client import HAError
from budget.recurring import series as S
from budget.recurring.series import Conditions
from budget.service import Service
from budget.settings import Settings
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


def test_excluded_category_is_not_a_large_expense(conn: sqlite3.Connection) -> None:
    """„Poza budżetem” (np. spłata kredytu) nie jest dużym wydatkiem."""
    txn_id = _txn(conn, "-900000.00", "2026-10-19", "Całkowita spłata", kind="other")
    assert [a.txn.id for a in _find(conn)] == [txn_id]

    conn.execute(
        "UPDATE txn SET category_id = 230, category_source = 'manual' WHERE id = ?", (txn_id,)
    )

    assert _find(conn) == []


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


# --- push o alertach (M39 E2) -------------------------------------------------------------

NOW = datetime(2026, 10, 20, 8, 0, tzinfo=ZoneInfo("Europe/Warsaw"))


class FakeHA:
    available = True

    def __init__(self, fail_first: int = 0, status: int | None = 400) -> None:
        self.sent: list[tuple[str, str, str, Any]] = []
        self.fail_first = fail_first  # tyle pierwszych wysyłek rzuca HAError
        self.status = status

    async def notify(self, service: str, title: str, message: str, data: Any = None) -> None:
        await asyncio.sleep(0)  # oddaje sterowanie: wyścig dwóch odświeżeń
        if self.fail_first > 0:
            self.fail_first -= 1
            raise HAError("chwilowo niedostępne", self.status)
        self.sent.append((service, title, message, data))


def _push_service(service: Service, ha: FakeHA, target: str | None = "notify.osoba") -> Service:
    service.settings = Settings(**{**service.settings.model_dump(), "alert_notify_service": target})
    service.ha = ha  # type: ignore[assignment]
    service.notifier.panel_url = "/app/x_budget"
    db.kv_set(service.conn, alerts.SINCE_KEY, "2026-01-01")
    _accounts(service.conn)
    return service


def _accounts(conn: sqlite3.Connection) -> None:
    now = now_iso()
    conn.execute(
        "INSERT INTO account (id, kind, iban, currency, created_at) "
        "VALUES (1, 'current', 'PL00111122223333444455556666', 'PLN', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO account (id, kind, currency, created_at) VALUES (2, 'card', 'PLN', ?)", (now,)
    )


async def test_large_spend_pushed_once(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    ha = FakeHA()
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep Testowy")
    await service.push_alerts()
    await service.push_alerts()
    assert len(ha.sent) == 1
    target, title, _, data = ha.sent[0]
    assert target == "notify.osoba"
    assert title.startswith("Duży wydatek: Sklep Testowy")
    assert data["clickAction"].startswith("/app/x_budget/transactions?")
    assert data["url"] == data["clickAction"]
    assert db.kv_get(service.conn, "alerts_pushed") == {str(_only_id(service.conn)): "2026-10-19"}


def _only_id(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT id FROM txn").fetchone()
    return int(row[0])


async def test_double_charge_pushed(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    ha = FakeHA()
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-30.00", "2026-10-18", "Sklep Testowy")
    _txn(service.conn, "-30.00", "2026-10-19", "Sklep Testowy")
    await service.push_alerts()
    assert len(ha.sent) == 1
    assert ha.sent[0][1].startswith("Możliwe podwójne obciążenie: Sklep Testowy")


async def test_fee_not_pushed(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    ha = FakeHA()
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-5.00", "2026-10-19", "Bank Testowy", kind="fee")
    await service.push_alerts()
    assert ha.sent == []


async def test_both_kinds_one_push_double_wins(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA()
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-900.00", "2026-10-18", "Sklep Testowy")
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep Testowy")
    await service.push_alerts()
    assert len(ha.sent) == 2
    later = [s for s in ha.sent if "(19.10)" in s[1]]
    assert len(later) == 1 and later[0][1].startswith("Możliwe podwójne obciążenie")


async def test_no_option_no_push(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    ha = FakeHA()
    _push_service(service, ha, target=None)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep Testowy")
    await service.push_alerts()
    assert ha.sent == []
    assert db.kv_get(service.conn, "alerts_pushed") is None


async def test_failed_push_retried_next_time(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA(fail_first=1)
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep Testowy")
    await service.push_alerts()
    assert ha.sent == []
    assert db.kv_get(service.conn, "alerts_pushed") is None
    await service.push_alerts()
    assert len(ha.sent) == 1


async def test_one_failed_push_does_not_block_other(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA(fail_first=1)
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-900.00", "2026-10-18", "Sklep A")
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep B")
    await service.push_alerts()
    assert len(ha.sent) == 1
    assert len(db.kv_get(service.conn, "alerts_pushed")) == 1
    await service.push_alerts()
    assert len(ha.sent) == 2


async def test_parallel_refresh_pushes_once(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA()
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep Testowy")
    await asyncio.gather(service.push_alerts(), service.push_alerts())
    assert len(ha.sent) == 1


async def test_old_pushed_entry_pruned(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    ha = FakeHA()
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    db.kv_set(service.conn, "alerts_pushed", {"999": "2026-09-01"})
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep Testowy")
    await service.push_alerts()
    pushed = db.kv_get(service.conn, "alerts_pushed")
    assert "999" not in pushed and len(pushed) == 1


async def test_refresh_pushes_and_survives_error(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA()
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep Testowy")
    await service.refresh()
    assert len(ha.sent) == 1

    async def boom() -> None:
        raise RuntimeError("test")

    monkeypatch.setattr(service, "push_alerts", boom)
    await service.refresh()  # nie rzuca


def _two_large(service: Service, monkeypatch: pytest.MonkeyPatch, ha: FakeHA) -> None:
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-900.00", "2026-10-18", "Sklep A")
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep B")


def _error_cards(service: Service) -> list[inbox.Item]:
    return [i for i in service.inbox_all() if i.kind == "alerts_push"]


async def test_connection_error_stops_batch_and_shows_card(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA(fail_first=1, status=None)
    _two_large(service, monkeypatch, ha)
    await service.push_alerts()
    assert ha.sent == []
    (card,) = _error_cards(service)
    assert card.severity == "error" and "notify.osoba" in card.detail
    await service.push_alerts()
    assert len(ha.sent) == 2
    assert _error_cards(service) == []


async def test_read_timeout_is_not_resent(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SlowHA(FakeHA):
        async def notify(self, service: str, title: str, message: str, data: Any = None) -> None:
            await super().notify(service, title, message, data)
            if len(self.sent) == 1:
                raise HAError("POST: ReadTimeout") from httpx.ReadTimeout("t")

    ha = SlowHA()
    _two_large(service, monkeypatch, ha)
    await service.push_alerts()
    await service.push_alerts()
    assert len(ha.sent) == 2
    assert len({s[1] for s in ha.sent}) == 2


async def test_deleted_card_is_not_pushed(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA()
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep Testowy")
    (card,) = [i for i in service.inbox_all() if i.key.startswith("alert_large")]
    inbox.delete(service.conn, card.key)
    await service.push_alerts()
    assert ha.sent == []


async def test_lowering_minimum_does_not_push_older(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA()
    _push_service(service, ha)
    monkeypatch.setattr(service, "now", lambda: NOW)
    _txn(service.conn, "-100.00", "2026-10-18", "Sklep A")
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep B")
    service.set_alert_min(50)
    await service.push_alerts()
    assert [s[1].split(",")[0] for s in ha.sent] == ["Duży wydatek: Sklep B"]


def test_own_piggy_and_savings_transfers_are_skipped(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _txn(conn, "-900.00", "2026-10-18", "Skarbonka Testowa")
    second = _txn(conn, "-901.00", "2026-10-19", "Oszczednosci Testowe")
    monkeypatch.setattr(Snapshot, "piggy_ids", lambda self: {first})
    monkeypatch.setattr(Snapshot, "savings_ids", lambda self: {second})

    assert _find(conn) == []


def test_p95_of_distinct_amounts(conn: sqlite3.Connection) -> None:
    _history(conn, [f"-{600 + i}.00" for i in range(21)])  # p95 = 619
    _txn(conn, "-619.00", "2026-10-10")
    _txn(conn, "-619.50", "2026-10-11")

    (alert,) = _find(conn)

    assert (alert.txn.amount, alert.usual) == (Decimal("-619.50"), Decimal("619.00"))


def test_same_day_and_later_payments_are_not_baseline(conn: sqlite3.Connection) -> None:
    _history(conn, ["-500.00"] * 5)
    _txn(conn, "-700.00", "2026-10-10")
    _txn(conn, "-800.00", "2026-10-10")
    _txn(conn, "-5000.00", "2026-10-12")

    usual = {a.txn.amount: a.usual for a in _find(conn) if a.kind == "large"}

    assert usual[Decimal("-700.00")] == usual[Decimal("-800.00")] == Decimal("500.00")


def test_merchant_base_wins_over_category(conn: sqlite3.Connection) -> None:
    cat = sid(conn, "prezenty")
    for i in range(10):
        _txn(conn, "-2000.00", f"2026-02-{i + 1:02}", f"Sklep {i}", category_id=cat)
    _history(conn, ["-500.00"] * 5)
    _txn(conn, "-600.00", "2026-10-10", category_id=cat)

    (alert,) = _find(conn)

    assert alert.usual == Decimal("500.00")


@pytest.mark.parametrize("kind", ["card_repayment", "interest"])
def test_excluded_kinds(conn: sqlite3.Connection, kind: str) -> None:
    _txn(conn, "-900.00", "2026-10-10", kind=kind)

    assert _find(conn) == []


def test_double_with_earlier_charge_before_window(conn: sqlite3.Connection) -> None:
    _txn(conn, "-30.00", "2026-10-06")  # przed oknem 14 dni
    later = _txn(conn, "-30.00", "2026-10-07")

    assert [(a.kind, a.txn.id) for a in _find(conn)] == [("double", later)]
