"""Notowania WIBOR 3M i POLSTR 1M: parsery, dzień ustalenia stawki, odczyt i stan."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx

from budget import inbox, loan, wibor
from budget.snapshot import Snapshot
from budget.storage import db

from .test_categorize_engine import conn
from .test_loan import make

__all__ = ["conn"]

PAGE = (
    '<tr><td>Data</td>\n<td class="textBold">2026-09-04</td></tr>\n'
    '<tr><td><a href="wibor?rateDate=&rateChartType=1m">WIBOR 1M</a></td>'
    '<td class="textBold change down"> 3,77% (-0,0300) </td></tr>\n'
    '<tr><td><a href="wibor?rateDate=&rateChartType=3m">WIBOR 3M</a></td>\n'
    '  <td class="textBold change down">\n      3,80%\n      (-0,0100)\n  </td></tr>'
)
NOW = datetime(2026, 10, 12, 7, 0)
FIXTURES = Path(__file__).parent / "fixtures"
CURRENT = (FIXTURES / "gpw_polstr_current.html").read_text(encoding="utf-8")
HISTORY = (FIXTURES / "gpw_polstr_history.html").read_text(encoding="utf-8")


def test_parse_reads_3m_row_and_rejects_changed_layout() -> None:
    assert wibor.parse(PAGE) == (date(2026, 9, 4), Decimal("3.80"))
    with pytest.raises(wibor.WibError):
        wibor.parse("<html>zmieniony układ</html>")


def test_fixing_day_skips_weekends() -> None:
    assert wibor.fixing_day(date(2026, 9, 9), "WIBOR3M") == date(2026, 9, 4)  # śr → pt (lag 3)
    assert wibor.fixing_day(date(2026, 12, 9), "WIBOR3M") == date(2026, 12, 4)
    assert wibor.fixing_day(date(2026, 12, 7), "WIBOR3M") == date(2026, 12, 2)  # pn → śr


def feed(table: dict[date | None, tuple[date, str]]) -> wibor.Fetch:
    async def get(day: date | None) -> dict[date, Decimal]:
        found, value = table[day]
        return {found: Decimal(value)}

    return get


async def test_refresh_stores_latest_and_backfills_fixing_day(conn: sqlite3.Connection) -> None:
    get = feed({None: (date(2026, 10, 9), "3.88"), date(2026, 9, 4): (date(2026, 9, 4), "3.80")})
    await wibor.refresh(conn, NOW, "WIBOR3M", [date(2026, 9, 4)], get)
    assert wibor.quotes(conn, "WIBOR3M") == {
        date(2026, 9, 4): Decimal("3.80"),
        date(2026, 10, 9): Decimal("3.88"),
    }
    assert wibor.at(conn, "WIBOR3M", date(2026, 9, 9)) == (date(2026, 9, 4), Decimal("3.80"))
    assert wibor.at(conn, "WIBOR3M", date(2026, 9, 3)) is None
    assert wibor.error(conn, "WIBOR3M") is None


async def test_refresh_does_not_refetch_covered_day(conn: sqlite3.Connection) -> None:
    get = feed({None: (date(2026, 10, 9), "3.88"), date(2026, 10, 7): (date(2026, 10, 6), "3.85")})
    await wibor.refresh(conn, NOW, "WIBOR3M", [date(2026, 10, 7)], get)  # 7.10 → notowanie z 6.10
    again = feed({None: (date(2026, 10, 9), "3.88")})
    await wibor.refresh(conn, NOW, "WIBOR3M", [date(2026, 10, 7)], again)
    assert wibor.error(conn, "WIBOR3M") is None  # nie pytał o 7.10 (brak w `feed` = błąd)
    assert wibor.at(conn, "WIBOR3M", date(2026, 10, 7)) == (date(2026, 10, 6), Decimal("3.85"))


async def test_refresh_swallows_errors_keeps_quotes_and_clears_on_success(
    conn: sqlite3.Connection,
) -> None:
    await wibor.refresh(conn, NOW, "WIBOR3M", (), feed({None: (date(2026, 10, 9), "3.88")}))

    async def boom(day: date | None) -> dict[date, Decimal]:
        raise wibor.WibError("zmiana układu")

    await wibor.refresh(conn, datetime(2026, 10, 13, 7), "WIBOR3M", (), boom)
    await wibor.refresh(conn, datetime(2026, 10, 14, 7), "WIBOR3M", (), boom)
    err = wibor.error(conn, "WIBOR3M")
    assert err is not None and "zmiana układu" in err[0] and err[1] == datetime(2026, 10, 13, 7)
    assert wibor.at(conn, "WIBOR3M", date(2026, 10, 12)) == (date(2026, 10, 9), Decimal("3.88"))
    await wibor.refresh(
        conn, datetime(2026, 10, 15, 7), "WIBOR3M", (), feed({None: (date(2026, 10, 9), "3.88")})
    )
    assert wibor.error(conn, "WIBOR3M") is None


async def test_error_card_appears_after_alert_days_only(conn: sqlite3.Connection) -> None:
    async def boom(day: date | None) -> dict[date, Decimal]:
        raise wibor.WibError("zmiana układu")

    await wibor.refresh(conn, datetime(2026, 10, 10, 7), "WIBOR3M", (), boom)
    make(conn)

    def cards(day: int) -> list[inbox.Item]:
        ctx = inbox.Context(datetime(2026, 10, day, 7), Snapshot(conn))
        return inbox.source_stale(conn, ctx, inbox.BalanceMemo())

    assert cards(13) == []  # równo 3 dni to jeszcze nie „ponad”
    (card,) = cards(14)
    assert card.kind == "source:quotes:WIBOR3M" and "10.10" in card.detail


def test_error_card_only_for_indexes_of_active_loans(conn: sqlite3.Connection) -> None:
    broken = {"error": "WibError: układ", "error_since": "2026-10-01T07:00:00"}
    db.kv_set(conn, "wibor", broken)
    db.kv_set(conn, "polstr1m", broken)

    def titles() -> list[str]:
        ctx = inbox.Context(datetime(2026, 10, 12, 7), Snapshot(conn))
        return [c.title for c in inbox.source_stale(conn, ctx, inbox.BalanceMemo())]

    assert titles() == []
    make(conn, reference_index="POLSTR1M")
    assert titles() == ["Nie mogę odczytać POLSTR 1M (od 01.10)"]
    make(conn, name="B")
    assert titles() == [f"Nie mogę odczytać {i} (od 01.10)" for i in ("POLSTR 1M", "WIBOR 3M")]


def test_error_card_also_for_the_index_of_the_compared_loan(conn: sqlite3.Connection) -> None:
    db.kv_set(conn, "wibor", {"error": "WibError: układ", "error_since": "2026-10-01T07:00:00"})
    old = make(conn, name="Stary", rate_reset_date="2026-01-20")
    loan.archive(conn, old)
    make(conn, reference_index="POLSTR1M", compare_loan_id=str(old))
    ctx = inbox.Context(datetime(2026, 10, 12, 7), Snapshot(conn))
    (card,) = inbox.source_stale(conn, ctx, inbox.BalanceMemo())
    assert card.title == "Nie mogę odczytać WIBOR 3M (od 01.10)"
    assert "starych notowań" in card.detail and "Prognoza raty" not in card.detail


def test_parse_polstr_takes_1m_row_of_the_polstr_table() -> None:
    found = wibor.parse_polstr(CURRENT)
    assert len(found) == 5
    assert found[date(2026, 12, 8)] == Decimal("3.60567")
    assert found[date(2026, 12, 2)] == Decimal("3.62716")


def test_parse_polstr_history_survives_sloppy_markup() -> None:
    assert wibor.parse_polstr_history(HISTORY) == {
        date(2026, 12, 1): Decimal("3.63106"),
        date(2026, 11, 30): Decimal("3.48022"),
        date(2026, 11, 27): Decimal("3.48265"),
    }


@pytest.mark.parametrize(
    ("parse", "page"),
    [
        (wibor.parse_polstr, "<html>zmieniony układ</html>"),
        (wibor.parse_polstr, CURRENT.replace(">1M in %<", ">1 month<")),
        (wibor.parse_polstr, CURRENT.replace("3.60567", "n/a")),
        (wibor.parse_polstr_history, "<html>zmieniony układ</html>"),
        (wibor.parse_polstr_history, HISTORY.replace(">1M</td>", ">2M</td>")),
        (wibor.parse_polstr_history, HISTORY.replace(">POLSTR Compound Rate<", ">Inne<")),
    ],
)
def test_changed_polstr_layout_is_an_error(
    parse: Callable[[str], dict[date, Decimal]], page: str
) -> None:
    with pytest.raises(wibor.WibError):
        parse(page)


@respx.mock
async def test_fetch_polstr_reads_history_only_for_older_days() -> None:
    now = respx.get(wibor.POLSTR_URL).mock(return_value=httpx.Response(200, text=CURRENT))
    old = respx.get(wibor.POLSTR_HISTORY_URL).mock(return_value=httpx.Response(200, text=HISTORY))
    assert len(await wibor.fetch_polstr()) == 5
    assert date(2026, 12, 4) in await wibor.fetch_polstr(date(2026, 12, 5))  # sobota
    assert old.call_count == 0
    assert (await wibor.fetch_polstr(date(2026, 11, 30)))[date(2026, 11, 30)] == Decimal("3.48022")
    assert now.call_count == 3 and old.call_count == 1
    with pytest.raises(wibor.WibError):
        await wibor.fetch_polstr(date(2026, 10, 1))


@pytest.mark.parametrize(
    ("reset", "expected"),
    [
        (date(2026, 12, 9), date(2026, 12, 9)),  # bez opóźnienia
        (date(2026, 12, 5), date(2026, 12, 4)),  # sobota → piątek
        (date(2026, 12, 6), date(2026, 12, 4)),  # niedziela → piątek
    ],
)
def test_polstr_fixing_day_is_the_reset_day_or_friday(reset: date, expected: date) -> None:
    assert wibor.fixing_day(reset, "POLSTR1M") == expected


async def test_polstr_backfills_unless_the_exact_day_is_stored(conn: sqlite3.Connection) -> None:
    """Notowanie z dnia wcześniejszego to inna stawka — dzień fixingu trzeba dociągnąć."""
    asked: list[date | None] = []

    async def get(day: date | None) -> dict[date, Decimal]:
        asked.append(day)
        if day is None:
            return {date(2026, 10, 9): Decimal("3.60"), date(2026, 10, 6): Decimal("3.61")}
        return {day: Decimal("3.62")}

    wanted = [date(2026, 10, 6), date(2026, 10, 7), date(2026, 10, 12)]
    await wibor.refresh(conn, NOW, "POLSTR1M", wanted, get)
    assert asked == [None, date(2026, 10, 7)]
    assert wibor.at(conn, "POLSTR1M", date(2026, 10, 7)) == (date(2026, 10, 7), Decimal("3.62"))
    assert wibor.quotes(conn, "WIBOR3M") == {}  # osobne klucze


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "30.001", "-1.001", "1e9"])
def test_parse_polstr_rejects_impossible_values(bad: str) -> None:
    with pytest.raises(wibor.WibError):
        wibor.parse_polstr(CURRENT.replace("3.60567", bad))
    with pytest.raises(wibor.WibError):
        wibor.parse_polstr_history(HISTORY.replace("3.63106", bad))


@pytest.mark.parametrize("bad", ["30,01", "-1,01", "380,00"])
def test_parse_wibor_rejects_values_out_of_range(bad: str) -> None:
    with pytest.raises(wibor.WibError):
        wibor.parse(PAGE.replace("3,80%", f"{bad}%"))


@respx.mock
async def test_dated_fetch_does_not_treat_bad_value_as_holiday() -> None:
    route = respx.get(url__startswith=wibor.URL).mock(
        return_value=httpx.Response(200, text=PAGE.replace("3,80%", "380,00%"))
    )
    with pytest.raises(wibor.WibValueError):
        await wibor.fetch(date(2026, 9, 4))
    assert route.call_count == 1


@pytest.mark.parametrize("edge", ["-1", "30"])
def test_parsers_accept_range_edges(edge: str) -> None:
    assert wibor.parse(PAGE.replace("3,80%", f"{edge},00%"))[1] == Decimal(edge)
    found = wibor.parse_polstr(CURRENT.replace("3.60567", edge))
    assert found[date(2026, 12, 8)] == Decimal(edge)


@pytest.mark.parametrize(("latest", "stale"), [("2026-10-02", False), ("2026-10-01", True)])
async def test_polstr_page_older_than_ten_days_is_an_error(
    conn: sqlite3.Connection, latest: str, stale: bool
) -> None:
    day = date.fromisoformat(latest)
    await wibor.refresh(conn, NOW, "POLSTR1M", (), feed({None: (day, "3.60")}))
    assert (wibor.error(conn, "POLSTR1M") is not None) is stale
    assert wibor.quotes(conn, "POLSTR1M") == {day: Decimal("3.60")}


async def test_wibor_page_that_stopped_updating_is_an_error(conn: sqlite3.Connection) -> None:
    await wibor.refresh(conn, NOW, "WIBOR3M", (), feed({None: (date(2026, 9, 1), "3.80")}))
    err = wibor.error(conn, "WIBOR3M")
    assert err is not None and "2026-09-01" in err[0]
    assert wibor.quotes(conn, "WIBOR3M")  # notowanie i tak zostaje


async def test_trimming_keeps_quotes_covering_wanted_days(conn: sqlite3.Connection) -> None:
    old = {date(2025, 1, 1) + timedelta(days=i): Decimal("3.00") for i in range(10)}
    newer = {date(2026, 1, 1) + timedelta(days=i): Decimal("3.50") for i in range(wibor.KEEP)}
    newer[date(2026, 10, 9)] = Decimal("3.60")
    db.kv_set(conn, "polstr1m", {"quotes": wibor.dump_quotes({**old, **newer})})
    get = feed({None: (date(2026, 10, 9), "3.60"), date(2025, 1, 12): (date(2025, 1, 10), "3.00")})
    # 8.01 to dokładne notowanie; 12.01 to dzień wolny — pokrywają go notowania sprzed niego
    await wibor.refresh(conn, NOW, "POLSTR1M", [date(2025, 1, 8), date(2025, 1, 12)], get)
    kept = wibor.quotes(conn, "POLSTR1M")
    assert wibor.error(conn, "POLSTR1M") is None
    assert date(2025, 1, 8) in kept and date(2025, 1, 10) in kept
    assert date(2025, 1, 1) not in kept
    assert sorted(kept)[-wibor.KEEP :] == sorted(newer)[-wibor.KEEP :]
