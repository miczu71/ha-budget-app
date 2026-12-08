"""Alerty dzwonka o wydatkach (M39 E1): duży wydatek, podwójne obciążenie, nowa opłata bankowa.

Liczone z migawki księgi (`Snapshot`) przy każdym odświeżeniu dzwonka. Świeże są tylko transakcje
z ostatnich `CARD_DAYS` dni, nie wcześniej niż dzień włączenia alertów (`since`), więc pierwsze
uruchomienie nie alarmuje o historii.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from budget.categorize import taxonomy
from budget.kinds import Kind
from budget.normalize import fold
from budget.recurring import series
from budget.storage import db

if TYPE_CHECKING:
    from budget.snapshot import Snapshot

SINCE_KEY = "alerts_since"  # kv: dzień włączenia alertów (ISO)
MIN_KEY = "alert_large_min"  # kv: próg dużego wydatku w zł
PUSH_ERROR_KEY = "alerts_push_error"  # kv: cel ostatniej nieudanej wysyłki pusha, None po udanej
DEFAULT_MIN = 500
MAX_MIN = 1_000_000
CARD_DAYS = 14  # alert dotyczy transakcji z tylu ostatnich dni
BASE_DAYS = 365  # historia do bazy porównawczej
MERCHANT_BASE = 5  # tyle wcześniejszych płatności u sprzedawcy, by go porównać
CATEGORY_BASE = 10  # tyle wcześniejszych płatności w kategorii, gdy sprzedawcy brakuje
DOUBLE_DAYS = 1  # najwyżej tyle dni między dwiema identycznymi płatnościami
DOUBLE_MIN = Decimal("20")
EXCLUDED_KINDS = frozenset({Kind.FEE, Kind.LOAN, Kind.CARD_REPAYMENT, Kind.INTEREST})


def since(conn: sqlite3.Connection, today: date) -> date:
    """Dzień włączenia alertów; pierwsze wywołanie zapisuje `today`."""
    stored = db.kv_get(conn, SINCE_KEY)
    if stored:
        return date.fromisoformat(str(stored))
    db.kv_set(conn, SINCE_KEY, today.isoformat())
    return today


def min_amount(conn: sqlite3.Connection) -> int:
    value = db.kv_get(conn, MIN_KEY)
    return DEFAULT_MIN if value is None else int(value)


def set_min_amount(conn: sqlite3.Connection, value: int) -> None:
    db.kv_set(conn, MIN_KEY, int(value))


@dataclass(frozen=True)
class Alert:
    kind: Literal["large", "double", "fee"]
    txn: series.Candidate
    usual: Decimal | None = None  # p95 bazy (tylko `large`)
    other_day: date | None = None  # dzień wcześniejszej transakcji (tylko `double`)


def find(snap: Snapshot, today: date) -> list[Alert]:
    conn = snap.conn
    start = max(since(conn, today), today - timedelta(days=CARD_DAYS - 1))
    cands = [t for t in snap.candidates() if t.amount < 0]
    fresh = [t for t in cands if start <= t.day <= today]
    if not fresh:
        return []
    out = [Alert("fee", t) for t in fresh if t.facts.kind == Kind.FEE]
    skip = series.covered_ids(snap.members()) | snap.piggy_ids() | snap.savings_ids()
    outside = {c.id for c in taxonomy.all_categories(conn).values() if c.flex_group == "excluded"}
    low = start - timedelta(days=BASE_DAYS)  # starsze nie wejdą do żadnej bazy
    pop = [
        t
        for t in cands
        if t.day >= low
        and t.id not in skip
        and t.facts.kind not in EXCLUDED_KINDS
        and t.category_id not in outside
    ]
    keys = {t.id: fold(t.merchant or t.description) for t in pop}
    fresh_pop = [t for t in pop if start <= t.day <= today]
    out += _large(pop, keys, fresh_pop, Decimal(min_amount(conn)))
    out += _double(pop, keys, fresh_pop)
    return out


def _large(
    pop: list[series.Candidate],
    keys: dict[int, str],
    fresh: list[series.Candidate],
    minimum: Decimal,
) -> list[Alert]:
    out = []
    for t in fresh:
        amount = -t.amount
        if amount < minimum:
            continue
        base = _baseline(pop, keys, t)
        usual = None if base is None else _p95(base)
        if usual is None or amount > usual:
            out.append(Alert("large", t, usual=usual))
    return out


def _baseline(
    pop: list[series.Candidate], keys: dict[int, str], t: series.Candidate
) -> list[Decimal] | None:
    """Kwoty wcześniejszych płatności (ściśle przed dniem `t`, do `BASE_DAYS`): u sprzedawcy,
    a gdy go brakuje — w kategorii. None, gdy żadna baza nie ma dość wpisów."""
    low = t.day - timedelta(days=BASE_DAYS)
    earlier = [p for p in pop if low <= p.day < t.day]
    key = keys[t.id]
    if key:
        same = [-p.amount for p in earlier if keys[p.id] == key]
        if len(same) >= MERCHANT_BASE:
            return same
    if t.category_id is not None:
        cat = [-p.amount for p in earlier if p.category_id == t.category_id]
        if len(cat) >= CATEGORY_BASE:
            return cat
    return None


def _p95(values: list[Decimal]) -> Decimal:
    ordered = sorted(values)
    return ordered[(95 * (len(ordered) - 1) + 99) // 100]


def _double(
    pop: list[series.Candidate], keys: dict[int, str], fresh: list[series.Candidate]
) -> list[Alert]:
    """Ta sama kwota, ten sam sprzedawca i konto, najwyżej dzień wcześniej (wcześniejsza
    w populacji, także nieświeża); alert dotyczy późniejszej."""
    index: dict[tuple[str, int, Decimal], list[series.Candidate]] = {}
    for p in pop:
        if keys[p.id]:
            index.setdefault((keys[p.id], p.facts.account_id, p.amount), []).append(p)
    out = []
    for t in fresh:
        if t.facts.kind == Kind.CASH or -t.amount < DOUBLE_MIN or not keys[t.id]:
            continue
        for p in index.get((keys[t.id], t.facts.account_id, t.amount), []):
            if (p.day, p.id) >= (t.day, t.id):
                break
            if (t.day - p.day).days <= DOUBLE_DAYS:
                out.append(Alert("double", t, other_day=p.day))
                break
    return out
