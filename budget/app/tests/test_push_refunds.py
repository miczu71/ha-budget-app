"""Push o zaległym zwrocie (M40 E2): raz na oczekiwanie, tą samą drogą co alerty wydatków."""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

import httpx
import pytest

from budget import inbox, refunds
from budget.ha_client import HAError
from budget.service import REFUNDS_PUSHED_KEY, Service
from budget.storage import db

from .test_alerts import NOW, FakeHA, _error_cards, _push_service, _txn
from .test_categorize_engine import add
from .test_web import service

__all__ = ["service"]


def _setup(service: Service, monkeypatch: pytest.MonkeyPatch, ha: FakeHA, **extra: Any) -> None:
    _push_service(service, ha, **extra)
    monkeypatch.setattr(service, "now", lambda: NOW)


def _refund(service: Service, merchant: str = "Sklep X", due: date = date(2026, 10, 10)) -> int:
    txn_id = add(
        service.conn,
        "-100.00",
        description=f"zakup {merchant}",
        day="2026-09-01",
        merchant=merchant,
    )
    return refunds.expect(service.conn, txn_id, None, date(2026, 9, 2), due)


def _titles(ha: FakeHA) -> list[str]:
    return [s[1].split(",")[0] for s in ha.sent]


async def test_overdue_refund_pushed_once(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA()
    _setup(service, monkeypatch, ha)
    refund_id = _refund(service)

    await service.push_alerts()
    await service.push_alerts()

    ((target, title, message, data),) = ha.sent
    assert target == "notify.osoba"
    assert title.startswith("Brak zwrotu: Sklep X, ")
    assert message
    assert data == {
        "clickAction": "/app/x_budget/faktury/zwroty",
        "url": "/app/x_budget/faktury/zwroty",
    }
    assert db.kv_get(service.conn, REFUNDS_PUSHED_KEY) == [refund_id]


async def test_not_yet_overdue_is_not_pushed(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA()
    _setup(service, monkeypatch, ha)
    _refund(service, due=NOW.date())

    await service.push_alerts()

    assert ha.sent == []


async def test_no_option_no_refund_push(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    ha = FakeHA()
    _setup(service, monkeypatch, ha, target=None)
    _refund(service)

    await service.push_alerts()

    assert ha.sent == []
    assert db.kv_get(service.conn, REFUNDS_PUSHED_KEY) is None


async def test_alerts_go_before_refunds(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    ha = FakeHA()
    _setup(service, monkeypatch, ha)
    _refund(service)
    _txn(service.conn, "-900.00", "2026-10-19", "Sklep A")

    await service.push_alerts()

    assert _titles(ha) == ["Duży wydatek: Sklep A", "Brak zwrotu: Sklep X"]


@pytest.mark.parametrize("hide", ["dismiss", "delete"])
async def test_hidden_card_is_not_pushed(
    service: Service, monkeypatch: pytest.MonkeyPatch, hide: str
) -> None:
    ha = FakeHA()
    _setup(service, monkeypatch, ha)
    _refund(service)
    (card,) = [i for i in service.inbox_all() if i.kind.startswith("refund_overdue")]
    if hide == "delete":
        inbox.delete(service.conn, card.key)
    else:
        inbox.dismiss(service.conn, card.key, [card])

    await service.push_alerts()

    assert ha.sent == []


async def test_http_error_goes_to_next_and_retries(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA(fail_first=1)
    _setup(service, monkeypatch, ha)
    first = _refund(service, "Sklep A", date(2026, 10, 9))
    second = _refund(service, "Sklep B")

    await service.push_alerts()

    assert _titles(ha) == ["Brak zwrotu: Sklep B"]
    assert db.kv_get(service.conn, REFUNDS_PUSHED_KEY) == [second]
    assert _error_cards(service) == []  # ostatnia wysyłka udana, jak przy alertach
    await service.push_alerts()
    assert _titles(ha) == ["Brak zwrotu: Sklep B", "Brak zwrotu: Sklep A"]
    assert db.kv_get(service.conn, REFUNDS_PUSHED_KEY) == sorted([first, second])


async def test_failed_refund_push_leaves_error_card(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA(fail_first=1)
    _setup(service, monkeypatch, ha)
    _refund(service)

    await service.push_alerts()

    (card,) = _error_cards(service)
    assert "notify.osoba" in card.detail
    assert db.kv_get(service.conn, REFUNDS_PUSHED_KEY) is None
    await service.push_alerts()
    assert len(ha.sent) == 1
    assert _error_cards(service) == []


@pytest.mark.parametrize("with_alert", [True, False])
async def test_connection_error_stops_everything(
    service: Service, monkeypatch: pytest.MonkeyPatch, with_alert: bool
) -> None:
    ha = FakeHA(fail_first=1, status=None)
    _setup(service, monkeypatch, ha)
    _refund(service, "Sklep A", date(2026, 10, 9))
    _refund(service, "Sklep B")
    if with_alert:
        _txn(service.conn, "-900.00", "2026-10-19", "Sklep C")

    await service.push_alerts()

    assert ha.sent == []
    assert len(_error_cards(service)) == 1
    await service.push_alerts()
    assert len(ha.sent) == 2 + with_alert


@pytest.mark.parametrize("with_alert", [True, False])
async def test_read_timeout_counts_as_sent_and_stops(
    service: Service, monkeypatch: pytest.MonkeyPatch, with_alert: bool
) -> None:
    class SlowHA(FakeHA):
        async def notify(self, service: str, title: str, message: str, data: Any = None) -> None:
            await super().notify(service, title, message, data)
            if len(self.sent) == 1:
                raise HAError("POST: ReadTimeout") from httpx.ReadTimeout("t")

    ha = SlowHA()
    _setup(service, monkeypatch, ha)
    _refund(service, "Sklep A", date(2026, 10, 9))
    _refund(service, "Sklep B")
    if with_alert:
        _txn(service.conn, "-900.00", "2026-10-19", "Sklep C")

    await service.push_alerts()

    assert len(ha.sent) == 1
    await service.push_alerts()
    assert len(ha.sent) == 2 + with_alert
    assert len({s[1] for s in ha.sent}) == len(ha.sent)


async def test_pushed_ids_pruned_to_still_overdue(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA()
    _setup(service, monkeypatch, ha)
    first = _refund(service, "Sklep A")
    second = _refund(service, "Sklep B")
    await service.push_alerts()
    refunds.close(service.conn, first)

    await service.push_alerts()

    assert db.kv_get(service.conn, REFUNDS_PUSHED_KEY) == [second]
    refunds.close(service.conn, second)
    await service.push_alerts()
    assert db.kv_get(service.conn, REFUNDS_PUSHED_KEY) is None
    assert len(ha.sent) == 2


async def test_parallel_refresh_pushes_refund_once(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = FakeHA()
    _setup(service, monkeypatch, ha)
    _refund(service)

    await asyncio.gather(service.push_alerts(), service.push_alerts())

    assert len(ha.sent) == 1


async def test_failed_refund_push_is_logged(
    service: Service, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ha = FakeHA(fail_first=1)
    _setup(service, monkeypatch, ha)
    refund_id = _refund(service)

    await service.push_alerts()

    assert f"Zaległy zwrot {refund_id} do notify.osoba" in caplog.text
