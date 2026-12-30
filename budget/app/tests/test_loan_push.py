"""M41 E5b: push w dniu raty, push przy dużej zmianie wskaźnika i godzinne sprawdzanie notowania."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from budget import loan, loan_sim, money, summary, wibor
from budget.service import Service
from budget.settings import Settings, SettingsError, load_settings
from budget.snapshot import Snapshot

from .test_categorize_engine import conn
from .test_loan import make, quotes
from .test_loan_reprice import FEB, MAR, feed, polstr
from .test_web import _client, service

__all__ = ["conn", "service"]

WAW = ZoneInfo("Europe/Warsaw")
PP = Decimal("0.1")


def zl(value: Decimal | int) -> str:
    return money.pl(Decimal(value), "PLN")


def level(balance: str | Decimal, rate: str, n: int) -> Decimal:
    return loan._annuity(Decimal(balance), Decimal(rate), n, "1")


def pushes(c: sqlite3.Connection, day: date, pp: Decimal = PP) -> list[summary.Message]:
    now = datetime(day.year, day.month, day.day, 7, tzinfo=WAW)
    return [
        m for m in summary.due(Snapshot(c), now, loan_alert_pp=pp) if m.kind.startswith("loan_")
    ]


def send(c: sqlite3.Connection, day: date, pp: Decimal = PP) -> list[summary.Message]:
    found = pushes(c, day, pp)
    for msg in found:
        summary.mark_sent(c, msg)
    return found


# --- dzień raty ------------------------------------------------------------------------------


def test_rate_day_push_after_a_rise(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)
    feed(conn, {"2026-02-20": "5.00000"})
    loan_sim.reprice(conn, FEB)
    (msg,) = send(conn, FEB)
    assert (msg.kind, msg.period) == (f"loan_reset_{lo.id}", "2026-02-20")
    assert "7,00%" in msg.title
    assert "POLSTR 1M 5,00%" in msg.text and "marża 2,00%" in msg.text
    assert "oprocentowanie 7,00% (+1,00 p.p.)" in msg.text
    new, old = level("110283.51", "7", 11), level("110283.51", "6", 11)
    assert f"Następna rata 20.03: {zl(new)} (+{zl(new - old)})" in msg.text
    assert send(conn, FEB) == [] and send(conn, date(2026, 2, 23)) == []


def test_rate_day_push_after_a_fall(conn: sqlite3.Connection) -> None:
    polstr(conn)
    feed(conn, {"2026-02-20": "3.50000"})
    loan_sim.reprice(conn, FEB)
    (msg,) = pushes(conn, FEB)
    new, old = level("110283.51", "5.5", 11), level("110283.51", "6", 11)
    assert "oprocentowanie 5,50% (−0,50 p.p.)" in msg.text
    assert f"{zl(new)} (−{zl(old - new)})" in msg.text


def test_rate_day_push_when_rate_did_not_change(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)
    feed(conn, {"2026-02-20": "4.00000"})
    loan_sim.reprice(conn, FEB)
    (msg,) = send(conn, FEB)
    assert (msg.kind, msg.period) == (f"loan_reset_{lo.id}", "2026-02-20")
    assert "oprocentowanie 6,00% (bez zmian)" in msg.text
    following = loan.schedule(lo)[1]
    assert f"Następna rata 20.03: {zl(following.payment)} (bez zmian)" in msg.text
    assert send(conn, FEB) == []


def test_effect_ignores_the_broken_first_installment(conn: sqlite3.Connection) -> None:
    lo = polstr(conn, principal_date="2026-01-05", rate_reset_date="2026-01-20")
    paid = loan.schedule(lo)[0]
    feed(conn, {"2026-01-20": "5.00000"})
    loan_sim.reprice(conn, date(2026, 1, 20))
    (msg,) = pushes(conn, date(2026, 1, 20))
    new, old = level(paid.balance, "7", 12), level(paid.balance, "6", 12)
    assert new - paid.payment != new - old
    assert f"{zl(new)} (+{zl(new - old)})" in msg.text


@pytest.mark.parametrize("day", [date(2026, 2, 19), date(2026, 2, 24)])
def test_rate_day_push_only_in_the_window(conn: sqlite3.Connection, day: date) -> None:
    polstr(conn)
    feed(conn, {"2026-02-20": "4.00000"})
    assert pushes(conn, day, Decimal(0)) == []


def test_no_rate_day_push_without_quote_or_after_manual_change(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)
    assert pushes(conn, FEB, Decimal(0)) == []  # bez notowania
    feed(conn, {"2026-02-20": "5.00000"})
    loan_sim.reprice(conn, FEB)
    make(conn, loan_id=lo.id, reference_index="POLSTR1M", principal="120000",
         principal_date="2026-01-20", last_payment_date="2027-01-20",
         rate_reset_date="2026-02-20", reference_rate="5")  # fmt: skip
    assert pushes(conn, FEB, Decimal(0)) == []  # cofnięte ręcznie
    # kredyt wpisany po dniu zmiany bez przeliczenia: też cisza
    polstr(conn, name="B", principal_date="2026-02-20", reference_rate="5")
    assert pushes(conn, FEB, Decimal(0)) == []


def test_manual_case_keeps_the_old_text(conn: sqlite3.Connection) -> None:
    polstr(conn)
    feed(conn, {"2026-02-20": "5.00000"})  # bez przeliczenia: kredyt czeka na korektę
    (msg,) = pushes(conn, date(2026, 2, 21))
    assert "zaktualizuj kredyt" in msg.text


# --- duża zmiana wskaźnika -------------------------------------------------------------------


def repriced(c: sqlite3.Connection, **kw: object) -> loan.Loan:
    """Po przeliczeniu 20.02: stawka 5,00, następna zmiana 20.03."""
    lo = polstr(c, **kw)
    feed(c, {"2026-02-20": "5.00000"})
    loan_sim.reprice(c, FEB)
    summary.mark_sent(c, summary.Message(f"loan_reset_{lo.id}", "2026-02-20", "", ""))
    return loan.get(c, lo.id)


def quote(c: sqlite3.Connection, day: str, value: str) -> None:
    feed(c, {"2026-02-20": "5.00000", day: value})


def test_drift_push_steps_directions_and_dedup(conn: sqlite3.Connection) -> None:
    lo = repriced(conn)
    day = date(2026, 3, 5)
    quote(conn, "2026-03-04", "5.09999")
    assert send(conn, day) == []
    quote(conn, "2026-03-04", "5.10000")
    (msg,) = send(conn, day)
    assert (msg.kind, msg.period) == (f"loan_drift_{lo.id}_up", "2026-03-20:1")
    assert "POLSTR 1M 5,10% (notowanie z 04.03)" in msg.text and "+0,10 p.p." in msg.text
    balance = next(r for r in loan.schedule(lo) if r.day == MAR).balance
    up = level(balance, "7.1", 10) - level(balance, "7", 10)
    assert f"Gdyby tak zostało do 20.03, rata +{zl(up)}" in msg.text
    assert send(conn, day) == []
    quote(conn, "2026-03-04", "5.19000")
    assert send(conn, day) == []  # ten sam krok
    quote(conn, "2026-03-04", "5.20000")
    assert [m.period for m in send(conn, day)] == ["2026-03-20:2"]
    quote(conn, "2026-03-04", "5.00000")
    assert send(conn, day) == []
    quote(conn, "2026-03-04", "5.12000")
    assert send(conn, day) == []  # powrót nie ponawia
    quote(conn, "2026-03-04", "4.85000")
    (down,) = send(conn, day)
    assert (down.kind, down.period) == (f"loan_drift_{lo.id}_down", "2026-03-20:1")
    less = level(balance, "7", 10) - level(balance, "6.85", 10)
    assert "−0,15 p.p." in down.text and f"rata −{zl(less)}" in down.text
    quote(conn, "2026-03-04", "5.20000")
    assert send(conn, day) == []


def test_drift_push_starts_again_in_the_next_period(conn: sqlite3.Connection) -> None:
    repriced(conn)
    quote(conn, "2026-03-04", "5.30000")
    assert [m.period for m in send(conn, date(2026, 3, 5))] == ["2026-03-20:3"]
    feed(conn, {"2026-03-20": "5.00000", "2026-03-24": "5.10000"})
    found = send(conn, date(2026, 3, 25))
    assert [m.period for m in found] == ["2026-04-20:1"]


def test_drift_push_off_and_silent_days(conn: sqlite3.Connection) -> None:
    repriced(conn)
    quote(conn, "2026-03-04", "5.50000")
    assert pushes(conn, date(2026, 3, 5), Decimal(0)) == []
    # dzień zmiany (stawka bez zmian): tylko push o racie
    feed(conn, {"2026-03-20": "5.00000"})
    assert [m.kind[:10] for m in pushes(conn, MAR)] == ["loan_reset"]
    # zmiana czeka na notowanie
    feed(conn, {"2026-03-19": "5.50000"})
    assert pushes(conn, date(2026, 3, 21)) == []


def test_drift_push_not_for_pending_last_period_or_wibor(conn: sqlite3.Connection) -> None:
    polstr(conn, name="A")  # nieprzeliczony: czeka na korektę
    polstr(conn, name="B", last_payment_date="2026-03-20", rate_reset_date="2026-03-20")
    make(conn, name="C", rate_reset_date="2026-01-09")
    feed(conn, {"2026-02-20": "5.00000", "2026-03-04": "5.50000"})
    quotes(conn, {"2026-03-04": "9.00"})
    assert [m for m in pushes(conn, date(2026, 3, 5)) if "drift" in m.kind] == []


def test_wibor_loan_gets_no_new_pushes(conn: sqlite3.Connection) -> None:
    make(conn, rate_reset_date="2026-03-09")
    quotes(conn, {"2026-03-04": "4.00", "2026-03-09": "9.00"})
    assert pushes(conn, date(2026, 3, 9)) == []


def test_option_default_and_range(tmp_path: Path) -> None:
    def load(body: str) -> Settings:
        path = tmp_path / "options.json"
        path.write_text(body, encoding="utf-8")
        return load_settings({"BUDGET_OPTIONS_PATH": str(path)})

    assert load("{}").loan_rate_alert_pp == PP
    assert load('{"loan_rate_alert_pp": 0.15}').loan_rate_alert_pp == Decimal("0.15")
    assert load('{"loan_rate_alert_pp": 0}').loan_rate_alert_pp == 0
    with pytest.raises(SettingsError, match="loan_rate_alert_pp"):
        load('{"loan_rate_alert_pp": 6}')


# --- pętla -----------------------------------------------------------------------------------


def test_awaiting_quote(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)

    def waiting(day: date, subject: loan.Loan = lo) -> bool:
        return loan_sim.awaiting_quote(conn, subject, day, summary.LOAN_RESET_DAYS)

    assert waiting(FEB) and waiting(date(2026, 2, 23))
    assert not waiting(date(2026, 2, 19)) and not waiting(date(2026, 2, 24))
    feed(conn, {"2026-02-20": "4.00000"})
    assert not waiting(FEB)
    assert not waiting(MAR, loan.get(conn, make(conn, name="W", rate_reset_date="2026-03-20")))


async def run_loop(
    service: Service, monkeypatch: pytest.MonkeyPatch, times: list[datetime]
) -> tuple[list[list[str]], list[float]]:
    """Obiegi pętli o kolejnych godzinach `times`: co wywołano i ile pętla chce spać."""
    rounds: list[list[str]] = [[]]
    waits: list[float] = []
    clock = iter(times)
    current = next(clock)

    class Stop(Exception):
        pass

    def step(name: str) -> object:
        async def call() -> None:
            rounds[-1].append(name)

        return call

    async def sleep(seconds: float) -> None:
        nonlocal current
        waits.append(seconds)
        following = next(clock, None)
        if following is None:
            raise Stop
        current = following
        rounds.append([])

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
    monkeypatch.setattr(service, "now", lambda: current)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        await service.summaries()
    return rounds, waits


async def test_loop_checks_hourly_while_quote_is_missing(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    polstr(service.conn)

    def at(hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 2, 20, hour, minute, tzinfo=WAW)

    rounds, waits = await run_loop(service, monkeypatch, [at(7), at(8), at(9)])
    assert waits == [3600, 3600, 3600]
    assert len(rounds[0]) == 7
    assert rounds[1] == rounds[2] == ["watch_wibor", "send_due_summaries"]


async def test_loop_does_not_oversleep_the_morning_run(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    polstr(service.conn)
    times = [datetime(2026, 2, 21, 6, 30, tzinfo=WAW), datetime(2026, 2, 21, 7, tzinfo=WAW)]
    rounds, waits = await run_loop(service, monkeypatch, times)
    assert waits[0] == 1800 and len(rounds[1]) == 7


async def test_slow_hourly_round_does_not_lose_the_morning_run(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    polstr(service.conn)
    clock = [datetime(2026, 2, 21, 5, 59, tzinfo=WAW)]
    rounds: list[list[str]] = [[]]

    class Stop(Exception):
        pass

    def step(name: str) -> object:
        async def call() -> None:
            rounds[-1].append(name)
            if name == "watch_wibor" and len(rounds) == 2:  # odczyt przeciągnął się przez 7:00
                clock[0] = datetime(2026, 2, 21, 7, 0, 5, tzinfo=WAW)

        return call

    async def sleep(seconds: float) -> None:
        if len(rounds) == 3:
            raise Stop
        if len(rounds) == 1:
            clock[0] = datetime(2026, 2, 21, 6, 59, 59, tzinfo=WAW)
        rounds.append([])

    # pierwszy obieg o 5:59 jest pełny i ustawia porę porannego na 7:00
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
    monkeypatch.setattr(service, "now", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        await service.summaries()
    assert [len(r) for r in rounds] == [7, 2, 7]


async def test_loop_sleeps_till_morning_when_nothing_is_awaited(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    polstr(service.conn)
    feed(service.conn, {"2026-02-20": "4.00000"})
    _, waits = await run_loop(service, monkeypatch, [datetime(2026, 2, 20, 7, tzinfo=WAW)])
    assert waits == [24 * 3600]


async def test_every_round_reads_the_quote_page(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    polstr(service.conn)
    asked: list[date | None] = []

    async def fetch(day: date | None = None) -> dict[date, Decimal]:
        asked.append(day)
        return {date(2026, 2, 19): Decimal("4.00000")}

    source = replace(wibor.SOURCES["POLSTR1M"], fetch=fetch)
    monkeypatch.setitem(wibor.SOURCES, "POLSTR1M", source)
    monkeypatch.setattr(service, "now", lambda: datetime(2026, 2, 20, 8, tzinfo=WAW))
    await service.watch_wibor()
    await service.watch_wibor()
    assert asked.count(None) == 2


# --- ekran -----------------------------------------------------------------------------------


async def test_loan_page_explains_both_pushes(service: Service) -> None:
    polstr(service.conn)
    async with _client(service) as client:
        page = (await client.get("/loan")).text
    assert "Powiadomienia na telefon" in page and "0,1 p.p." in page
    assert "usługi podsumowań" in page


async def test_loan_page_says_drift_push_is_off(service: Service) -> None:
    polstr(service.conn)
    service.settings = service.settings.model_copy(update={"loan_rate_alert_pp": Decimal(0)})
    async with _client(service) as client:
        page = (await client.get("/loan")).text
    assert "jest wyłączone" in page


async def test_wibor_loan_page_has_no_push_text(service: Service) -> None:
    make(service.conn, rate_reset_date="2026-03-09")
    async with _client(service) as client:
        page = (await client.get("/loan")).text
    assert "Powiadomienia na telefon" not in page


async def test_loop_retries_hourly_after_a_failed_summary(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.summary_retry = True
    times = [datetime(2026, 2, 21, 7, tzinfo=WAW), datetime(2026, 2, 21, 8, tzinfo=WAW)]
    _, waits = await run_loop(service, monkeypatch, times)
    assert waits[0] == 3600
