"""Historia stóp i wykres na ekranie Kredyt (M41 E5): dociąganie, scalanie, zakresy, trasy."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx

from budget import rate_history, wibor
from budget.service import Service
from budget.storage import db
from budget.web import charts

from .test_categorize_engine import conn
from .test_web import INGRESS, _client, service
from .test_web_loan import NEW

__all__ = ["conn", "service"]

NOW = datetime(2026, 10, 12, 7, 0)
TODAY = NOW.date()
FIXTURES = Path(__file__).parent / "fixtures"
WIB, POL = "WIBOR3M", "POLSTR1M"


class Bankier:
    """Sztuczny odczyt WIBOR: ostatnie notowanie i notowanie z końca miesiąca; liczy pytania."""

    def __init__(self, fail_on: date | None = None) -> None:
        self.asked: list[date | None] = []
        self.fail_on = fail_on

    async def __call__(self, day: date | None = None) -> dict[date, Decimal]:
        self.asked.append(day)
        if day is not None and day == self.fail_on:
            raise wibor.WibError("strona padła")
        return {day or date(2026, 10, 9): Decimal("3.80")}


async def polstr() -> dict[date, Decimal]:
    return {date(2026, 1, 2): Decimal("3.90000"), date(2026, 10, 9): Decimal("3.70000")}


async def run(c: sqlite3.Connection, bankier: Bankier, now: datetime = NOW) -> None:
    await rate_history.refresh(c, now, get_wibor=bankier, get_polstr=polstr, pause=0)


async def test_backfill_reads_one_quote_per_closed_month(conn: sqlite3.Connection) -> None:
    bankier = Bankier()
    await run(conn, bankier)
    assert bankier.asked[0] is None and len(bankier.asked) == 121
    # od najnowszego; koniec miesiąca w weekend → piątek
    assert bankier.asked[1:3] == [date(2026, 9, 30), date(2026, 8, 31)]
    assert date(2026, 5, 29) in bankier.asked and bankier.asked[-1] == date(2016, 10, 31)
    assert len(rate_history.quotes(conn, WIB)) == 121  # bez limitu `wibor.KEEP`
    assert rate_history.quotes(conn, POL)[date(2026, 1, 2)] == Decimal("3.90000")
    assert rate_history.error(conn, WIB) is None
    assert wibor.quotes(conn, WIB) == {} and wibor.quotes(conn, POL) == {}  # osobny zapis


async def test_once_a_day_then_only_latest(conn: sqlite3.Connection) -> None:
    await run(conn, Bankier())
    again = Bankier()
    await run(conn, again, NOW + timedelta(hours=5))
    assert again.asked == []
    await run(conn, again, NOW + timedelta(days=1))
    assert again.asked == [None]


async def test_error_keeps_what_was_read_and_next_run_resumes(conn: sqlite3.Connection) -> None:
    await run(conn, Bankier(fail_on=date(2026, 7, 31)))
    assert set(rate_history.quotes(conn, WIB)) == {
        date(2026, 10, 9),
        date(2026, 9, 30),
        date(2026, 8, 31),
    }
    assert "strona padła" in (rate_history.error(conn, WIB) or "")
    assert rate_history.error(conn, POL) is None  # drugi wskaźnik nie cierpi
    retry = Bankier()
    await run(conn, retry, NOW + timedelta(hours=1))  # nieudany przebieg można powtórzyć
    assert retry.asked[:2] == [None, date(2026, 7, 31)] and len(retry.asked) == 119
    assert len(rate_history.quotes(conn, WIB)) == 121 and rate_history.error(conn, WIB) is None


async def test_quote_from_another_month_is_an_error(conn: sqlite3.Connection) -> None:
    asked: list[date | None] = []

    async def ignores_date(day: date | None = None) -> dict[date, Decimal]:
        asked.append(day)
        return {date(2026, 10, 9): Decimal("3.80")}

    await rate_history.refresh(conn, NOW, get_wibor=ignores_date, get_polstr=polstr, pause=0)
    assert len(asked) == 2 and rate_history.error(conn, WIB)  # nie pyta 120 razy na darmo


async def test_stored_quotes_join_history_and_cover_their_months(
    conn: sqlite3.Connection,
) -> None:
    db.kv_set(conn, "wibor", {"quotes": {"2026-09-04": "3.85"}})
    db.kv_set(conn, "polstr1m", {"quotes": {"2025-12-31": "4.00000"}})
    bankier = Bankier()
    await run(conn, bankier)
    assert date(2026, 9, 30) not in bankier.asked and len(bankier.asked) == 120
    assert rate_history.quotes(conn, WIB)[date(2026, 9, 4)] == Decimal("3.85")
    assert date(2025, 12, 31) in rate_history.quotes(conn, POL)


async def test_refresh_never_raises(conn: sqlite3.Connection) -> None:
    async def broken(day: date | None = None) -> dict[date, Decimal]:
        raise httpx.ConnectError("brak sieci")

    async def broken_polstr() -> dict[date, Decimal]:
        raise wibor.WibError("zmieniony układ")

    await rate_history.refresh(conn, NOW, get_wibor=broken, get_polstr=broken_polstr, pause=0)
    assert "brak sieci" in (rate_history.error(conn, WIB) or "")
    assert "zmieniony układ" in (rate_history.error(conn, POL) or "")
    assert rate_history.quotes(conn, WIB) == {}


@respx.mock
async def test_polstr_history_reads_both_pages() -> None:
    for url, name in (
        (wibor.POLSTR_URL, "gpw_polstr_current.html"),
        (wibor.POLSTR_HISTORY_URL, "gpw_polstr_history.html"),
    ):
        html = (FIXTURES / name).read_text(encoding="utf-8")
        respx.get(url).mock(return_value=httpx.Response(200, text=html))
    current = wibor.parse_polstr((FIXTURES / "gpw_polstr_current.html").read_text("utf-8"))
    old = wibor.parse_polstr_history((FIXTURES / "gpw_polstr_history.html").read_text("utf-8"))
    assert await wibor.fetch_polstr_all() == {**old, **current}


def series(*rows: tuple[str, str]) -> dict[date, Decimal]:
    return {date.fromisoformat(d): Decimal(v) for d, v in rows}


def test_chart_x_is_proportional_to_time_and_ranges_cut_history() -> None:
    wib = series(
        ("2016-10-31", "1.73"),
        ("2026-07-31", "3.90"),
        ("2026-10-02", "3.80"),
        ("2026-10-12", "3.7"),
    )
    pol = series(("2026-10-02", "3.60000"))
    data = {"WIBOR 3M": wib, "POLSTR 1M": pol}
    chart = charts.rate_chart(data, TODAY, "1m")
    assert chart is not None and chart.start == date(2026, 9, 12)
    first, second = chart.lines
    xs = [float(p.split(",")[0]) for p in first.points.split()]
    span = chart.plot_right - chart.plot_left
    # notowanie sprzed zakresu stoi na lewej krawędzi, dalsze proporcjonalnie do czasu
    assert xs == pytest.approx(
        [chart.plot_left, chart.plot_left + span * 20 / 30, chart.plot_right], abs=0.1
    )
    assert second.points.count(",") == 1 and second.last == "3,60000"
    # odczyt: przesunięcie w dniach od początku zakresu, także to sprzed zakresu
    assert json.loads(chart.data)["series"][0][0] == [-43, "3,90"]
    full = charts.rate_chart(data, TODAY, "all")
    assert full is not None and full.start == date(2016, 10, 31)
    assert charts.rate_chart(data, TODAY, "zzz") == charts.rate_chart(data, TODAY, "1y")
    assert list(charts.RATE_RANGES) == ["1m", "3m", "6m", "1y", "3y", "5y", "all"]


def test_chart_without_data_is_none_and_missing_line_is_empty() -> None:
    assert charts.rate_chart({"WIBOR 3M": {}, "POLSTR 1M": {}}, TODAY, "1y") is None
    chart = charts.rate_chart(
        {"WIBOR 3M": series(("2026-10-02", "3.80")), "POLSTR 1M": {}}, TODAY, "all"
    )
    assert chart is not None and chart.lines[1].points == "" and chart.lines[1].last == "—"


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(service) as c:
        yield c


def stored(c: sqlite3.Connection, key: str, **state: object) -> None:
    db.kv_set(c, key, state)


async def test_loan_page_shows_chart_and_fragment_switches_range(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "now", lambda: NOW)
    assert 'id="loan-rates"' not in (await client.get("/loan")).text  # bez kredytu nie ma wykresu
    await client.post("/loan", data={**NEW, "reference_index": POL})
    empty = (await client.get("/loan")).text
    assert "Nie ma jeszcze notowań" in empty and "rate-svg" not in empty
    stored(service.conn, "rate_history_wibor3m", quotes={"2026-10-09": "3.80"})
    stored(service.conn, "rate_history_polstr1m", quotes={"2026-10-09": "3.70000"})
    page = (await client.get("/loan")).text
    assert "rate-svg" in page and "3,70000%" in page and "3,80%" in page
    assert f'hx-get="{INGRESS}/loan/rates?range=3m"' in page
    assert f'src="{INGRESS}/static/rate-chart.js?v=' in page
    assert "„Dom” liczy się wg POLSTR 1M" in page and "wskaźnik + marża" in page
    assert 'class="chip on" aria-pressed="true" hx-get="' + INGRESS + "/loan/rates?range=1y" in page
    part = (await client.get("/loan/rates?range=5y")).text
    assert "<html" not in part and 'id="loan-rates"' in part and "rate-svg" in part
    assert 'aria-pressed="true" hx-get="' + INGRESS + "/loan/rates?range=5y" in part
    assert (await client.get("/static/rate-chart.js")).status_code == 200


async def test_chart_reports_failed_read(client: httpx.AsyncClient, service: Service) -> None:
    await client.post("/loan", data=NEW)
    stored(service.conn, "rate_history_wibor3m", error="WibError: strona padła")
    page = (await client.get("/loan")).text
    assert "Odczyt WIBOR 3M się nie udał" in page and "rate-svg" not in page


async def test_service_reads_history_only_with_a_loan_and_never_raises(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[datetime] = []

    async def refresh(c: object, now: datetime) -> None:
        calls.append(now)
        raise RuntimeError("niespodzianka")

    monkeypatch.setattr(rate_history, "refresh", refresh)
    await service.watch_rate_history()
    assert calls == []
    await client.post("/loan", data=NEW)
    await service.watch_rate_history()
    assert len(calls) == 1


async def test_loop_reads_history_after_summaries(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    done: list[str] = []

    class Stop(BaseException):  # zwykły błąd pętla przeżywa
        pass

    def step(name: str) -> object:
        async def call() -> None:
            done.append(name)
            if name == "watch_rate_history":
                raise Stop

        return call

    for name in (
        "watch_promo",
        "watch_promo_velo",
        "watch_wibor",
        "watch_invest",
        "watch_invest_why",
        "send_due_summaries",
        "watch_rate_history",
    ):
        monkeypatch.setattr(service, name, step(name))
    with pytest.raises(Stop):
        await service.summaries()
    assert done[-2:] == ["send_due_summaries", "watch_rate_history"]
