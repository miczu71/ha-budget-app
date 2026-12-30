"""Terminy i statusy serii w miesiącu (M5b E2): co zapłacone, co jeszcze zejdzie / wpłynie.

Czysta logika na wynikach `series.assign` — bez zapytań do bazy. Liczą się tylko serie
aktywne. Termin serii miesięcznej to `anchor_day` (obcięty do długości miesiąca); kwartalnej
i rocznej — ostatnie wystąpienie przed miesiącem plus wielokrotność kadencji (seria bez
wystąpień Q/Y nie ma terminu; termin wyliczony, za który zapłacono do `MATCH_DAYS` dni później
już w kolejnym miesiącu, znika — zostaje termin w dniu płatności). Transakcja należy do
najbliższego terminu w promieniu `MATCH_DAYS` (terminy sąsiednich miesięcy też się liczą, więc
płatność 30. na termin 1. trafia do miesiąca terminu); poza
promieniem jest „dodatkowa” i tylko zwiększa „zapłacone” miesiąca, w którym padła.

Status terminu: zapłacone (jest transakcja), oczekiwane (do `WINDOW` dni po terminie),
spóźnione (później, miesiąc bieżący albo przyszły) i brak płatności (miesiąc już minął).
Spóźnione nadal liczą się do „jeszcze zejdzie / wpłynie”; brak płatności w minionym
miesiącu — nie. Termin, który użytkownik pominął („pomiń ten okres”, E3), ma status
„pominięte” i nie liczy się do „jeszcze zejdzie / wpłynie”. Termin serii w danym miesiącu
można przestawić ręcznie (M21 E1, np. faktyczna data wypłaty).

Przed `start_month` seria nie ma terminu; seria rat aktywnego kredytu ma w każdym miesiącu kwotę
z harmonogramu (M41 E3).
"""

from __future__ import annotations

import calendar
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal

from budget import loan, money
from budget.recurring import series as S
from budget.recurring.series import Candidate, Series
from budget.snapshot import Snapshot
from budget.spending import add_months, month_start
from budget.storage import db

WINDOW = 5  # dni po terminie, zanim płatność jest spóźniona
MATCH_DAYS = 15  # transakcja dalej niż tyle dni od każdego terminu jest „dodatkowa”
NEXT_DUE_MONTHS = 13  # jak daleko szukamy następnej płatności serii (roczna + zapas)
STEP = {"M": 1, "Q": 3, "Y": 12}

PAID, EXPECTED, LATE, MISSING, EXTRA, SKIPPED = (
    "paid",
    "expected",
    "late",
    "missing",
    "extra",
    "skipped",
)
STATUS_LABELS = {
    PAID: "zapłacone",
    EXPECTED: "oczekiwane",
    LATE: "spóźnione",
    MISSING: "brak płatności",
    EXTRA: "dodatkowa",
    SKIPPED: "pominięte",
}

# Decyzje użytkownika o zmianach serii: (id serii, okres RRRR-MM terminu, rodzaj) → decyzja.
Acks = Mapping[tuple[int, str, str], str]
# Ręczne terminy: (id serii, miesiąc RRRR-MM) → dzień w tym miesiącu zamiast wyliczonego.
Overrides = Mapping[tuple[int, str], date]
OVERRIDES_KEY = "due_overrides"  # kv: {"<id serii>:RRRR-MM": "RRRR-MM-DD"}


@dataclass(frozen=True)
class Due:
    series: Series
    due: date | None  # None = dodatkowa płatność bez terminu
    status: str
    txns: tuple[Candidate, ...] = ()
    manual: bool = False  # termin przestawiony ręcznie (`Overrides`)

    @property
    def paid_amount(self) -> Decimal:
        return sum((abs(t.amount) for t in self.txns), Decimal(0)).quantize(money.CENT)

    @property
    def sort_day(self) -> date:
        return self.due or self.txns[0].day


@dataclass
class MonthView:
    month: date
    rows: list[Due] = field(default_factory=list)

    def _sum(self, direction: str, statuses: tuple[str, ...], *, actual: bool) -> Decimal:
        total = Decimal(0)
        for d in self.rows:
            if d.series.direction == direction and d.status in statuses:
                total += d.paid_amount if actual else d.series.expected_amount
        return total.quantize(money.CENT)

    @property
    def out_paid(self) -> Decimal:
        return self._sum("out", (PAID, EXTRA), actual=True)

    @property
    def out_planned(self) -> Decimal:
        return self._sum("out", (EXPECTED, LATE), actual=False)

    @property
    def in_received(self) -> Decimal:
        return self._sum("in", (PAID, EXTRA), actual=True)

    @property
    def in_planned(self) -> Decimal:
        return self._sum("in", (EXPECTED, LATE), actual=False)

    def count(self, status: str) -> int:
        return sum(1 for d in self.rows if d.status == status)


def _clamped(year: int, month: int, day: int) -> date:
    return date(year, month, min(max(day, 1), calendar.monthrange(year, month)[1]))


def due_date(s: Series, members: Sequence[Candidate], month: date) -> date | None:
    """Termin serii w miesiącu `month` (pierwszy dzień) albo None, gdy w tym miesiącu go nie ma."""
    if s.start_month and month < s.start_month:
        return None
    if s.cadence == "M":
        return _clamped(month.year, month.month, s.anchor_day or 1)
    end = add_months(month, 1)
    ref = max((t.day for t in members if t.day < end), default=None)
    if ref is None:
        return None
    diff = (month.year * 12 + month.month) - (ref.year * 12 + ref.month)
    if diff < 0 or diff % STEP[s.cadence]:
        return None
    due = _clamped(month.year, month.month, ref.day)
    if diff and any(t.day >= end and (t.day - due).days <= MATCH_DAYS for t in members):
        return None  # płatność za ten termin przeszła na kolejny miesiąc i tam jest terminem
    return due


def next_due(
    s: Series, members: Sequence[Candidate], today: date, overrides: Overrides | None = None
) -> date | None:
    """Najbliższy termin serii od dziś (włącznie). Ręczne przestawienie w miesiącu (`overrides`)
    liczy się przed porównaniem z dniem dzisiejszym (termin z historii mógł już minąć)."""
    month = month_start(today)
    for n in range(NEXT_DUE_MONTHS):
        m = add_months(month, n)
        due = due_date(s, members, m)
        if due is None:
            continue
        if overrides:
            due = overrides.get((s.id, f"{m:%Y-%m}"), due)
        if due >= today:
            return due
    return None


def _status(due: date, today: date, month: date) -> str:
    if due + timedelta(days=WINDOW) >= today:
        return EXPECTED
    return LATE if month_start(today) <= month else MISSING


def month_view(
    series: Sequence[Series],
    members: Mapping[int, Sequence[Candidate]],
    month: date,
    today: date,
    acks: Acks | None = None,
    overrides: Overrides | None = None,
    plans: loan.Plans | None = None,
) -> MonthView:
    """Terminy aktywnych serii w miesiącu `month` ze statusami, po dacie terminu. `plans` —
    kwoty miesięczne serii rat z harmonogramów kredytów (`loan.series_plans`)."""
    acks, overrides = acks or {}, overrides or {}
    month = month_start(month)
    nxt = add_months(month, 1)
    view = MonthView(month)
    for s in series:
        if s.status != "active":
            continue
        txns = members.get(s.id, [])
        s = loan.with_month_amount(s, plans or {}, month)
        dues = {m: due_date(s, txns, m) for m in (add_months(month, -1), month, nxt)}
        dues = {m: d and overrides.get((s.id, f"{m:%Y-%m}"), d) for m, d in dues.items()}
        taken: dict[date, list[Candidate]] = {d: [] for d in dues.values() if d is not None}
        extras: list[Candidate] = []
        for t in txns:
            near = min(taken, key=lambda d: abs((d - t.day).days), default=None)
            if near is not None and abs((near - t.day).days) <= MATCH_DAYS:
                taken[near].append(t)
            elif month <= t.day < nxt:
                extras.append(t)
        due = dues[month]
        if due is not None:
            paid = tuple(taken[due])
            status = PAID if paid else _status(due, today, month)
            if status in (LATE, MISSING) and acks.get((s.id, f"{due:%Y-%m}", "late")) == "skip":
                status = SKIPPED
            manual = (s.id, f"{month:%Y-%m}") in overrides
            view.rows.append(Due(s, due, status, paid, manual))
        if extras:
            view.rows.append(Due(s, None, EXTRA, tuple(extras)))
    view.rows.sort(key=lambda d: (d.sort_day, d.series.name))
    return view


def history(
    s: Series,
    members: Sequence[Candidate],
    today: date,
    acks: Acks | None = None,
    overrides: Overrides | None = None,
    plans: loan.Plans | None = None,
) -> list[Due]:
    """Terminy serii od najstarszego do bieżącego miesiąca (ok. trzech kadencji wstecz).

    Terminy sprzed pierwszej transakcji serii są pominięte — nowa seria (np. ręczna) nie ma
    „braków” z czasu, zanim istniała."""
    if not members:
        return []
    current = month_start(today)
    first = members[0].day - timedelta(days=MATCH_DAYS)
    rows: list[Due] = []
    for back in range(STEP[s.cadence] * 3, -1, -1):
        month = add_months(current, -back)
        view = month_view([s], {s.id: members}, month, today, acks, overrides, plans)
        rows += [d for d in view.rows if d.due is not None and d.due >= first]
    return rows


def acks_from_db(conn: sqlite3.Connection) -> dict[tuple[int, str, str], str]:
    return {
        (int(r["series_id"]), r["period"], r["kind"]): r["decision"]
        for r in conn.execute("SELECT series_id, period, kind, decision FROM series_ack")
    }


def overrides_from_db(conn: sqlite3.Connection) -> dict[tuple[int, str], date]:
    saved = db.kv_get(conn, OVERRIDES_KEY) or {}
    return {
        (int(sid), ym): date.fromisoformat(day)
        for key, day in saved.items()
        for sid, ym in [key.split(":")]
    }


def set_override(conn: sqlite3.Connection, series_id: int, month: date, day: date | None) -> None:
    """Ręczny termin serii w miesiącu `month` (None usuwa); wpisy sprzed 3 miesięcy odpadają."""
    oldest = f"{add_months(month_start(month), -3):%Y-%m}"
    saved = {
        f"{sid}:{ym}": d.isoformat()
        for (sid, ym), d in overrides_from_db(conn).items()
        if ym >= oldest
    }
    saved.pop(f"{series_id}:{month:%Y-%m}", None)
    if day is not None:
        saved[f"{series_id}:{month:%Y-%m}"] = day.isoformat()
    db.kv_set(conn, OVERRIDES_KEY, saved or None)


def carried(snap: Snapshot, today: date) -> list[Due]:
    """Niezapłacone terminy z poprzedniego miesiąca, najwyżej `MATCH_DAYS` dni po terminie —
    prognozy liczą je nadal jako „jeszcze zejdzie / wpłynie”."""
    members = snap.members()
    out = []
    for d in for_month(snap, add_months(month_start(today), -1), today).rows:
        txns = members.get(d.series.id)
        if (
            d.status in (EXPECTED, MISSING)
            and d.due is not None
            and (today - d.due).days <= MATCH_DAYS
            and txns  # nowa seria bez płatności nie ma zaległości sprzed swojego powstania
            and d.due >= txns[0].day - timedelta(days=MATCH_DAYS)
        ):
            status = _status(d.due, today, month_start(today))
            out.append(replace(d, status=status))
    return out


def for_month(snap: Snapshot, month: date, today: date) -> MonthView:
    """Widok miesiąca z bazy: aktywne serie + przynależność do nich."""
    all_series = S.all_series(snap.conn, ("active",))
    return month_view(
        all_series,
        snap.members(),
        month,
        today,
        acks_from_db(snap.conn),
        overrides_from_db(snap.conn),
        snap.series_plans(),
    )
