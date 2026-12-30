"""Notowania wskaźników kredytu: WIBOR 3M z bankier.pl (M9 E4), POLSTR 1M z GPW Benchmark (M41 E2).

WIBOR 3M: bank zmienia oprocentowanie kredytu co 3 miesiące w dniu zmiany, ale stawkę bierze
z notowania sprzed kilku dni roboczych (`FIXING_LAG`; skalibrowane: dla zmiany 9.09.2026 bank użył
3,80%, tyle co notowania z 3–4.09, a nie 3,83% z 9.09). POLSTR 1M: notowanie opublikowane w dniu
zmiany, a gdy to dzień wolny — z dnia roboczego przed nim. Add-on raz dziennie czyta ostatnie
notowania wskaźników używanych przez kredyty i zapisuje je w `kv` (klucz per wskaźnik); dla dnia
ustalenia stawki, którego nie ma jeszcze w zapisie, dociąga notowanie z daty.
Prognozy i powiadomienia budują `loan_sim`, `inbox` i `summary`; tu jest tylko odczyt, stan i daty.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx

from budget.logging_utils import describe
from budget.storage import db

log = logging.getLogger(__name__)

URL = "https://www.bankier.pl/mieszkaniowe/stopy-procentowe/wibor"
# bez `www` GPW Benchmark zrywa połączenie
POLSTR_URL = "https://www.gpwbenchmark.pl/index-data-and-statistics"  # ostatnie 5 notowań
POLSTR_HISTORY_URL = "https://www.gpwbenchmark.pl/delayed_data"  # historia, opóźniona o 5 dni
FIXING_LAG = 3  # WIBOR 3M: dni robocze między notowaniem a dniem zmiany oprocentowania
KEEP = 120  # tyle ostatnich notowań w zapisie
ERROR_ALERT_DAYS = 3  # tyle dni nieudanych odczytów → karta w dzwonku
LOOKBACK = 5  # dni wstecz szukania notowania, gdy dzień jest świętem
POLSTR_STALE_DAYS = 10  # najnowsze notowanie ze strony starsze niż tyle dni to błąd odczytu
RATE_MIN, RATE_MAX = Decimal(-1), Decimal(30)  # % — poza tym zakresem to nie jest stawka
_DAY = re.compile(r"<td>Data</td>\s*<td[^>]*>(\d{4}-\d{2}-\d{2})</td>")
_RATE = re.compile(r"rateChartType=3m\">WIBOR 3M</a></td>\s*<td[^>]*>\s*(-?\d+,\d+)%")

_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S)
# strona z historią zamyka część `<td>` znacznikiem `</th>`
_CELL = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.S)
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")

Fetch = Callable[[date | None], Awaitable[dict[date, Decimal]]]


class WibError(ValueError):
    pass


class WibValueError(WibError):
    """Notowanie jest na stronie, ale nie da się w nie uwierzyć (to nie święto)."""


def _checked(rate: Decimal) -> Decimal:
    """Stawka z notowania: skończona i w rozsądnym zakresie."""
    if not rate.is_finite() or not RATE_MIN <= rate <= RATE_MAX:
        raise WibValueError(f"Nieprawdopodobna stawka na stronie notowań: {rate}")
    return rate


def parse(html: str) -> tuple[date, Decimal]:
    """Dzień notowania i WIBOR 3M (%) ze strony; `WibError`, gdy układ strony się zmienił."""
    day, rate = _DAY.search(html), _RATE.search(html)
    if day is None or rate is None:
        raise WibError("Nie znaleziono WIBOR 3M na stronie notowań")
    value = _checked(Decimal(rate.group(1).replace(",", ".")))
    return date.fromisoformat(day.group(1)), value


def _rows(html: str) -> list[list[str]]:
    return [[c.strip() for c in _CELL.findall(row)] for row in _ROW.findall(html)]


def _polstr(pairs: Iterable[tuple[str, str]]) -> dict[date, Decimal]:
    """Pary (data, wartość) z tabeli; „-” to brak notowania, wszystko inne musi się dać odczytać."""
    try:
        found = {date.fromisoformat(d): _checked(Decimal(v)) for d, v in pairs if v != "-"}
    except WibError:
        raise
    except (ValueError, InvalidOperation) as exc:
        raise WibError("Nieczytelne notowanie POLSTR 1M na stronie") from exc
    if not found:
        raise WibError("Nie znaleziono POLSTR 1M na stronie notowań")
    return found


def parse_polstr(html: str) -> dict[date, Decimal]:
    """POLSTR 1M z tabeli „POLSTR Compound Rates” (daty w kolumnach)."""
    table = re.search(r">\s*POLSTR Compound Rates\s*</th>(.*?)</table>", html, re.S)
    rows = {r[0]: r[1:] for r in _rows(table.group(1)) if r} if table else {}
    days, values = rows.get("Index Date", []), rows.get("1M in %", [])
    if len(days) != len(values):
        raise WibError("Zmieniony układ tabeli POLSTR na stronie notowań")
    return _polstr(zip(days, values, strict=True))


def parse_polstr_history(html: str) -> dict[date, Decimal]:
    """POLSTR 1M z historii: daty w wierszach, 1M to trzecia komórka."""
    group = re.search(r">([^<>]*) Compound Rate</th>(.*?)</table>", html, re.S)
    rows = _rows(group.group(2)) if group and group.group(1).strip() == "POLSTR" else []
    if not any(r[:1] == ["Index Date"] and r[2:3] == ["1M"] for r in rows):
        raise WibError("Zmieniony układ historii POLSTR na stronie notowań")
    return _polstr((r[0], r[2]) for r in rows if len(r) > 2 and _ISO.fullmatch(r[0]))


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=20, headers={"User-Agent": "ha-budget-app"}, follow_redirects=True
    )


async def fetch(day: date | None = None) -> dict[date, Decimal]:
    """WIBOR 3M: ostatnie notowanie (`day` None) albo z `day`; w święto cofa się do poprzedniego."""
    async with _client() as client:
        for back in range(LOOKBACK if day else 1):
            want = day - timedelta(days=back) if day else None
            resp = await client.get(URL, params={"rateDate": want.isoformat()} if want else None)
            resp.raise_for_status()
            try:
                found, rate = parse(resp.text)
                return {found: rate}
            except WibValueError:
                raise
            except WibError:
                if want is None:
                    raise
    raise WibError(f"Brak notowania WIBOR 3M w {LOOKBACK} dni do {day}")


async def fetch_polstr(day: date | None = None) -> dict[date, Decimal]:
    """POLSTR 1M: wszystkie notowania ze strony bieżącej, a gdy nie ma na niej notowania z `day`
    ani z `LOOKBACK` dni wcześniej — wszystkie z historii."""
    async with _client() as client:
        for url, read in ((POLSTR_URL, parse_polstr), (POLSTR_HISTORY_URL, parse_polstr_history)):
            resp = await client.get(url)
            resp.raise_for_status()
            found = read(resp.text)
            if day is None or any(day - timedelta(days=LOOKBACK) <= d <= day for d in found):
                return found
    raise WibError(f"Brak notowania POLSTR 1M w {LOOKBACK} dni do {day}")


async def fetch_polstr_all() -> dict[date, Decimal]:
    """POLSTR 1M z obu stron naraz (wykres historii, M41 E5); świeższa strona wygrywa."""
    found: dict[date, Decimal] = {}
    async with _client() as client:
        for url, read in ((POLSTR_HISTORY_URL, parse_polstr_history), (POLSTR_URL, parse_polstr)):
            resp = await client.get(url)
            resp.raise_for_status()
            found.update(read(resp.text))
    return found


@dataclass(frozen=True)
class Source:
    key: str  # klucz `kv`
    lag: int  # dni robocze między notowaniem a dniem zmiany oprocentowania
    # tyle dni (z żądanym) zapisane notowanie pokrywa dzień; 1 = tylko dokładnie ten dzień
    cover: int
    fetch: Fetch
    stale_days: int | None = None  # None = wiek najnowszego notowania nie jest sprawdzany


WIBOR_STALE_DAYS = 10  # święta to najwyżej 5 dni bez notowania

# klucze jak `loan.INDEXES` (tam są etykiety)
SOURCES = {
    "WIBOR3M": Source("wibor", FIXING_LAG, LOOKBACK, fetch, WIBOR_STALE_DAYS),
    "POLSTR1M": Source("polstr1m", 0, 1, fetch_polstr, POLSTR_STALE_DAYS),
}


def fixing_day(reset: date, index: str) -> date:
    """Dzień notowania, z którego bank bierze stawkę zmiany oprocentowania w dniu `reset`."""
    d, left = reset, SOURCES[index].lag
    while left:
        d -= timedelta(days=1)
        left -= d.weekday() < 5
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _raw(conn: sqlite3.Connection, index: str) -> dict[str, object]:
    return db.kv_get(conn, SOURCES[index].key) or {}


def load_quotes(raw: object) -> dict[date, Decimal]:
    """Słownik notowań z zapisu w `kv` (brak albo inny typ: pusto)."""
    items = raw.items() if isinstance(raw, dict) else ()
    return {date.fromisoformat(k): Decimal(str(v)) for k, v in items}


def dump_quotes(known: dict[date, Decimal]) -> dict[str, str]:
    """Notowania do zapisu w `kv`, od najstarszych."""
    return {d.isoformat(): str(v) for d, v in sorted(known.items())}


def quotes(conn: sqlite3.Connection, index: str) -> dict[date, Decimal]:
    """Zapisane notowania wskaźnika: dzień → stawka (%)."""
    return load_quotes(_raw(conn, index).get("quotes"))


def at(conn: sqlite3.Connection, index: str, day: date) -> tuple[date, Decimal] | None:
    """Ostatnie zapisane notowanie z dnia `day` albo wcześniejsze (None: brak)."""
    known = [(d, v) for d, v in quotes(conn, index).items() if d <= day]
    return max(known, default=None)


def error(conn: sqlite3.Connection, index: str) -> tuple[str, datetime] | None:
    """Ostatni błąd odczytu i od kiedy trwa (None: odczyt działa)."""
    raw = _raw(conn, index)
    if not raw.get("error") or not raw.get("error_since"):
        return None
    return str(raw["error"]), datetime.fromisoformat(str(raw["error_since"]))


async def refresh(
    conn: sqlite3.Connection,
    now: datetime,
    index: str,
    wanted: Iterable[date] = (),
    get: Fetch | None = None,
) -> None:
    """Jeden odczyt wskaźnika; nigdy nie rzuca (błąd trafia do stanu i dzwonka). Dla każdego dnia
    z `wanted` (dni ustalenia stawki) bez notowania w zapisie dociąga notowanie z tej daty.
    Przycięcie zapisu do `KEEP` zostawia notowania pokrywające dni z `wanted`."""
    source = SOURCES[index]
    get = get or source.fetch
    raw = _raw(conn, index)
    known = quotes(conn, index)
    raw["checked"] = now.isoformat()
    wanted = list(wanted)
    try:
        found = await get(None)
        known.update(found)
        latest = max(found)
        for day in wanted:
            since = day - timedelta(days=source.cover)
            if day <= latest and not any(since < d <= day for d in known):
                known.update(await get(day))
        if source.stale_days is not None and (now.date() - latest).days > source.stale_days:
            raise WibError(f"Najnowsze notowanie na stronie jest z {latest}")
        raw.update(error=None, error_since=None)
    except Exception as exc:  # sieć, zmiana układu strony — wszystko ma być widoczne w panelu
        log.warning("Odczyt %s nieudany: %s", index, describe(exc))
        raw["error"] = f"{type(exc).__name__}: {exc}"[:200]
        if not raw.get("error_since"):
            raw["error_since"] = now.isoformat()
    keep = set(sorted(known)[-KEEP:])
    keep.update(d for d in known for day in wanted if 0 <= (day - d).days <= LOOKBACK)
    raw["quotes"] = dump_quotes({d: known[d] for d in keep})
    db.kv_set(conn, source.key, raw)
