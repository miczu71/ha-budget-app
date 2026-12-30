"""Kurs średni NBP, tabela A (M26 E1) — wycena salda walutowego (EUR) w majątku netto i dopasowanie
faktur w obcej walucie do płatności w złotych.

Odzyskane z wycofanego M23 (82ce0ff^), okrojone o część dla transakcji kartą. Kursy zapisane w
`fx_rate` (migracja 020); API zwraca najwyżej `MAX_SPAN` dni na zapytanie.
"""

from __future__ import annotations

import bisect
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx

from budget.storage import db

log = logging.getLogger(__name__)

URL = "https://api.nbp.pl/api/exchangerates/rates/A/{cur}/{start}/{end}/"
MAX_SPAN = 93  # dni w jednym zapytaniu (limit NBP)
LOOKBACK = 10  # dni wstecz szukania tabeli (weekend + święta)
FRESH_DAYS = 4  # starsza tabela niż tyle dni = dociągnij nowe
INVOICE_HISTORY = timedelta(days=200)  # zapas przed najstarszą fakturą w obcej walucie
INVOICE_MAX_AGE = timedelta(days=5 * 365)  # starsza data faktury to zwykle błąd odczytu
KEY = "fx_nbp"  # stan odczytu kursów dla kont (tabela źródeł)

Fetch = Callable[[str, date, date], Awaitable[dict[date, Decimal]]]


def parse(body: dict[str, Any]) -> dict[date, Decimal]:
    """Dzień tabeli → kurs średni z odpowiedzi NBP."""
    return {date.fromisoformat(r["effectiveDate"]): Decimal(str(r["mid"])) for r in body["rates"]}


def spans(start: date, end: date) -> list[tuple[date, date]]:
    """Zakres podzielony na kawałki po najwyżej `MAX_SPAN` dni (włącznie)."""
    out = []
    while start <= end:
        stop = min(start + timedelta(days=MAX_SPAN - 1), end)
        out.append((start, stop))
        start = stop + timedelta(days=1)
    return out


async def fetch(cur: str, start: date, end: date) -> dict[date, Decimal]:
    """Kursy z zakresu; pusty wynik, gdy NBP nie ma w nim tabel (404 „Brak danych”)."""
    out: dict[date, Decimal] = {}
    async with httpx.AsyncClient(timeout=20, headers={"Accept": "application/json"}) as client:
        for a, b in spans(start, end):
            resp = await client.get(URL.format(cur=cur.lower(), start=a, end=b))
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            out |= parse(resp.json())
    return out


def store(conn: sqlite3.Connection, cur: str, rates: dict[date, Decimal]) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO fx_rate (currency, day, mid) VALUES (?, ?, ?)",
        [(cur, d.isoformat(), str(v)) for d, v in rates.items()],
    )


class Rates:
    """Zapisane kursy wczytane raz; `get` = tabela z ostatniego dnia przed `day`."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._days: dict[str, list[date]] = {}
        self._mids: dict[str, list[Decimal]] = {}
        for cur, day, mid in conn.execute("SELECT currency, day, mid FROM fx_rate ORDER BY day"):
            self._days.setdefault(cur, []).append(date.fromisoformat(day))
            self._mids.setdefault(cur, []).append(Decimal(mid))

    def at(self, cur: str, day: date) -> tuple[date, Decimal] | None:
        """Tabela z `day` albo ostatnia wcześniejsza (wycena salda na koniec dnia): (dzień tabeli,
        kurs); None bez tabeli w `LOOKBACK` dniach."""
        days = self._days.get(cur, [])
        i = bisect.bisect_right(days, day) - 1
        if i < 0 or days[i] < day - timedelta(days=LOOKBACK):
            return None
        return days[i], self._mids[cur][i]

    def get(self, cur: str, day: date) -> Decimal | None:
        """None: brak tabeli w `LOOKBACK` dniach przed `day`."""
        days = self._days.get(cur, [])
        i = bisect.bisect_left(days, day) - 1
        if i < 0 or days[i] < day - timedelta(days=LOOKBACK):
            return None
        return self._mids[cur][i]

    def reach(self, cur: str, start: date) -> date:
        """Do którego dnia od `start` tabele idą bez przerwy dłuższej niż `LOOKBACK` dni (`start`,
        gdy brak ich już na początku)."""
        days = self._days.get(cur, [])
        for day in days[bisect.bisect_left(days, start) :]:
            if day - start > timedelta(days=LOOKBACK):
                break
            start = day
        return start


async def _pull(
    conn: sqlite3.Connection, cur: str, start: date, day: date, get: Fetch | None
) -> str | None:
    """Pobiera i zapisuje kursy jednej waluty; nieudane loguje i zwraca opis błędu."""
    try:
        found = await (get or fetch)(cur, start, day)
        if not found:  # np. waluta spoza tabeli A
            log.warning("Kursy NBP %s: brak tabel %s – %s", cur, start, day)
            return f"{cur}: brak tabel od {start:%d.%m.%Y}"
        store(conn, cur, found)
    except Exception as exc:  # sieć, NBP, baza
        log.warning("Kursy NBP %s nieudane (%s – %s): %r", cur, start, day, exc)
        return f"{cur}: {type(exc).__name__}: {exc}"[:200]
    return None


async def refresh(
    conn: sqlite3.Connection,
    day: date,
    get: Fetch | None = None,
    since: date | None = None,
    force: bool = False,
) -> None:
    """Dociąga kursy walut kont potrzebne do wyceny na `day` (od `since`, domyślnie `LOOKBACK` dni
    wstecz), gdy ostatnia tabela jest starsza niż `FRESH_DAYS`. Nigdy nie rzuca — brak kursu
    oznacza tylko pozycję bez wyceny w majątku. `force` pobiera także świeże kursy."""
    try:
        rates = Rates(conn)
        currencies = [
            r[0]
            for r in conn.execute("SELECT DISTINCT currency FROM account WHERE currency != 'PLN'")
        ]
    except Exception:
        log.exception("Kursy NBP: odczyt bazy nieudany")
        return
    errors = []
    asked = False
    for cur in sorted(currencies):
        found = rates.at(cur, day)
        if not force and since is None and found and found[0] >= day - timedelta(days=FRESH_DAYS):
            continue
        asked = True
        if error := await _pull(conn, cur, since or day - timedelta(days=LOOKBACK), day, get):
            errors.append(error)
    # bez zapytania do NBP wcześniejszy błąd zostaje — nic go nie odwołało
    if currencies and (asked or not (db.kv_get(conn, KEY) or {}).get("error")):
        _record(conn, "; ".join(errors)[:300])


def _record(conn: sqlite3.Connection, error: str) -> None:
    """Stan dla tabeli źródeł; „kursy świeże, nic do pobrania” też jest udanym odczytem."""
    now = db.now_iso()
    raw = db.kv_get(conn, KEY) or {}
    if error:
        raw.update(error=error, error_since=raw.get("error_since") or now)
    else:
        raw.update(ok_at=now, error=None, error_since=None)
    db.kv_set(conn, KEY, raw)


async def refresh_invoices(conn: sqlite3.Connection, day: date, get: Fetch | None = None) -> None:
    """Dociąga kursy walut faktur do `day`: od `INVOICE_HISTORY` przed najstarszą fakturą w danej
    walucie, a gdy tabele są już zapisane — tylko od pierwszej przerwy albo końca. Nigdy nie rzuca —
    brak kursu oznacza tylko fakturę bez dopasowania po kwocie."""
    try:
        rates = Rates(conn)
        wanted = [
            (str(cur), max(date.fromisoformat(oldest), day - INVOICE_MAX_AGE) - INVOICE_HISTORY)
            for cur, oldest in conn.execute(
                "SELECT currency, min(issued_on) FROM invoice "
                "WHERE currency NOT IN ('PLN', '') AND issued_on IS NOT NULL "
                "GROUP BY currency ORDER BY currency"
            )
        ]
    except Exception:
        log.exception("Kursy NBP: odczyt bazy nieudany")
        return
    for cur, start in wanted:
        have = rates.reach(cur, start)
        if have >= day - timedelta(days=FRESH_DAYS):
            continue
        await _pull(conn, cur, have, day, get)


def covers(conn: sqlite3.Connection, since: date) -> bool:
    """Każda waluta kont ma zapisany kurs z `LOOKBACK` dni od `since` (wycena historii możliwa)."""
    for (cur,) in conn.execute("SELECT DISTINCT currency FROM account WHERE currency != 'PLN'"):
        stop = (since + timedelta(days=LOOKBACK)).isoformat()
        if not conn.execute(
            "SELECT 1 FROM fx_rate WHERE currency = ? AND day BETWEEN ? AND ?",
            (cur, since.isoformat(), stop),
        ).fetchone():
            return False
    return True
