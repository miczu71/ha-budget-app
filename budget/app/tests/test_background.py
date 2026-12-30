"""Pętle w tle, ponawianie nieudanych odczytów i start MQTT (audyt 0.87.3)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import httpx
import pytest

from budget import __main__ as entry
from budget import invest_blogs, invest_sources, promo_watch
from budget.logging_utils import describe
from budget.service import Service
from budget.storage import db

from .test_categorize_engine import conn
from .test_loan_push import WAW, run_loop, service

__all__ = ["conn", "service"]

MORNING = datetime(2026, 2, 20, 7, tzinfo=WAW)


def test_describe_never_returns_empty_text() -> None:
    assert describe(httpx.ConnectTimeout("")) == "ConnectTimeout"
    assert describe(ValueError("zły układ")) == "zły układ"


async def test_failed_reads_are_retried_after_5_15_60_minutes(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.kv_set(service.conn, invest_sources.KEY, {"error": "obligacje: ConnectError"})
    db.kv_set(service.conn, promo_watch.KEY, {"error": "ConnectError"})
    times = [MORNING.replace(minute=m) for m in (0, 5, 20)] + [MORNING.replace(hour=8, minute=20)]
    rounds, waits = await run_loop(service, monkeypatch, times)
    assert waits[:3] == [300, 900, 3600] and waits[3] > 3600  # potem dopiero rano
    for again in rounds[1:]:
        assert {"watch_promo", "watch_invest"} <= set(again)
        assert "watch_promo_velo" not in again  # to się udało


async def test_loop_survives_an_unexpected_error(
    service: Service, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[str] = []

    class Stop(BaseException):
        pass

    async def boom() -> None:
        calls.append("x")
        if len(calls) == 2:
            raise Stop
        raise RuntimeError("awaria")

    async def sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(service, "watch_wibor", boom)
    monkeypatch.setattr(service, "watch_promo", _noop)
    monkeypatch.setattr(service, "watch_promo_velo", _noop)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        await service.summaries()
    assert len(calls) == 2 and "Błąd pętli" in caplog.text


async def _noop() -> None:
    return None


async def test_dead_task_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    async def die() -> None:
        raise RuntimeError("awaria zadania")

    task = asyncio.create_task(die(), name="próbne")
    task.add_done_callback(entry.report_task)
    with pytest.raises(RuntimeError):
        await task
    await asyncio.sleep(0)
    assert "próbne" in caplog.text and "awaria zadania" in caplog.text


async def test_mqtt_start_is_retried_until_the_broker_answers(
    service: Service, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    answers: list[dict[str, Any] | None] = [None, None, {"host": "broker", "port": 1883}]
    waits: list[float] = []
    ran: list[str] = []

    class Ha:
        available = True

        async def mqtt_service(self) -> dict[str, Any] | None:
            return answers.pop(0)

    class Publisher:
        def __init__(self, **kw: Any) -> None:
            self.host = kw["host"]

        async def run(self) -> None:
            ran.append(self.host)

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    async def refresh() -> None:
        ran.append("refresh")

    monkeypatch.setattr(entry.ha_publisher, "Publisher", Publisher)
    monkeypatch.setattr(service, "refresh", refresh)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with caplog.at_level(logging.WARNING):
        await entry.run_mqtt(Ha(), service)  # type: ignore[arg-type]
    assert waits == [10, 30] and ran == ["refresh", "broker"]


async def test_model_errors_alone_are_not_retried(service: Service) -> None:
    db.kv_set(service.conn, invest_blogs.KEY, {"error": "model: awaria", "retry": False})
    assert not service.sources_failed()
