"""Historia stóp WIBOR 3M i POLSTR 1M do wykresu na ekranie Kredyt (M41 E5).

Osobny zapis w `kv` (klucz per wskaźnik), bez limitu `wibor.KEEP`; notowania kredytu i ich stan
w `wibor` zostają nietknięte. WIBOR 3M: dla każdego z ostatnich `MONTHS` zamkniętych miesięcy bez
notowania jeden odczyt z końca miesiąca, potem codziennie ostatnie notowanie. POLSTR 1M: wszystko,
co jest na stronach GPW Benchmark.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from decimal import Decimal

from budget import wibor
from budget.logging_utils import describe
from budget.spending import add_months
from budget.storage import db

log = logging.getLogger(__name__)

MONTHS = 120  # tyle zamkniętych miesięcy historii WIBOR 3M
PAUSE = 0.5  # sekundy przerwy między odczytami miesięcy

Quotes = dict[date, Decimal]


def key(index: str) -> str:
    return f"rate_history_{index.lower()}"


def _raw(conn: sqlite3.Connection, index: str) -> dict[str, object]:
    return db.kv_get(conn, key(index)) or {}


def quotes(conn: sqlite3.Connection, index: str) -> Quotes:
    return wibor.load_quotes(_raw(conn, index).get("quotes"))


def error(conn: sqlite3.Connection, index: str) -> str | None:
    """Błąd ostatniego przebiegu (None: udany albo jeszcze żadnego)."""
    raw = _raw(conn, index).get("error")
    return str(raw) if raw else None


async def _backfill(
    known: Quotes, today: date, get: Callable[[date | None], Awaitable[Quotes]], pause: float
) -> None:
    """Dopisuje do `known` ostatnie notowanie i po jednym z brakujących miesięcy, od najnowszych."""
    known.update(await get(None))
    covered = {d.replace(day=1) for d in known}
    for back in range(1, MONTHS + 1):
        month = add_months(today, -back)
        if month in covered:
            continue
        end = add_months(month, 1) - timedelta(days=1)
        end -= timedelta(days=max(end.weekday() - 4, 0))  # weekend → piątek
        await asyncio.sleep(pause)
        found = await get(end)
        # strona oddająca inną datę niż pytana nie może kosztować 120 odczytów co dobę
        if not any(d.replace(day=1) == month for d in found):
            raise wibor.WibError(f"Brak notowania WIBOR 3M za {month:%m.%Y}")
        known.update(found)


async def refresh(
    conn: sqlite3.Connection,
    now: datetime,
    get_wibor: Callable[[date | None], Awaitable[Quotes]] | None = None,
    get_polstr: Callable[[], Awaitable[Quotes]] | None = None,
    pause: float = PAUSE,
) -> None:
    """Udany przebieg najwyżej raz na dobę (osobno dla wskaźnika); nigdy nie rzuca. Po błędzie
    to, co odczytane, zostaje, a następny przebieg dociąga resztę."""
    today = now.date()
    for index in wibor.SOURCES:
        raw = _raw(conn, index)
        if raw.get("done") == today.isoformat():
            continue
        known = quotes(conn, index) | wibor.quotes(conn, index)
        try:
            if index == "WIBOR3M":
                await _backfill(known, today, get_wibor or wibor.fetch, pause)
            else:
                known.update(await (get_polstr or wibor.fetch_polstr_all)())
            raw.update(error=None, done=today.isoformat())
        except Exception as exc:  # sieć, zmiana układu strony — widoczne pod wykresem
            log.warning("Historia %s nieudana: %s", index, describe(exc))
            raw["error"] = f"{type(exc).__name__}: {exc}"[:200]
        finally:  # także przy zamykaniu add-onu w trakcie dociągania
            raw["quotes"] = wibor.dump_quotes(known)
            db.kv_set(conn, key(index), raw)
