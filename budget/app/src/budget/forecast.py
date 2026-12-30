"""Prognoza „czy starczy do wypłaty” (M8 E1): wolne środki dzień po dniu do najbliższej wypłaty.

Wolne środki dziś = saldo rachunku PLN (dostępne, już bez autoryzacji) − bieżące zadłużenie karty.
Przyszłość: oczekiwane i spóźnione wydatki serii w ich terminach (spóźnione liczą się dziś),
wpływy serii przed wypłatą. Prognoza liczy wyłącznie pozycje znane i zaplanowane (Flexu nie
szacuje). Spóźniony wpływ nie jest wypłatą; do `LATE_INFLOW_GRACE` po terminie liczy się dziś
(przelew zwykle tylko się spóźnia), starszy nie zwiększa salda — nie wiadomo, kiedy dotrze.
Oczekiwany wpływ z terminem dziś liczy się dziś, ale też nie jest wypłatą.
Wypłata = najbliższy termin aktywnej
serii wpływowej o największej oczekiwanej kwocie (mniejsze wpływy do dnia wypłaty włącznie wchodzą
do salda — jak wydatki tego dnia, M21);
bez takiej serii horyzont kończy się z miesiącem. Saldo na dzień wypłaty jest przed jej
wpłynięciem, bo tam leży dno. Termin wypłaty w miesiącu można przestawić ręcznie (M21 E1,
`schedule.set_override`).
Nieopłacone faktury (M37 E5) schodzą w terminie (zaległe i bez terminu dziś); faktura z terminem
zastępuje szacunek najbliższego terminu serii swojego dostawcy. Faktury serii pokrytej skarbonką
płaci skarbonka tylko do jej salda.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal

from budget import card, flex, invoice_link, ledger, money, piggy
from budget.invoice_link import Bill
from budget.recurring import schedule
from budget.snapshot import Snapshot
from budget.spending import add_months, month_start, same_day_year_before
from budget.storage import db

ZERO = Decimal(0)
EXTRA_MONTHS = 2  # ile następnych miesięcy sprawdzamy, gdy bieżący nie ma już wypłaty
STALE_AFTER = timedelta(hours=24)
# Spóźniony wpływ (status LATE zaczyna się po `schedule.WINDOW` dniach) liczy się dziś jeszcze
# 2 dni dłużej, czyli do 7 dni po terminie; wyprowadzone z WINDOW, żeby zmiana jednego nie
# przesuwała po cichu drugiego.
LATE_INFLOW_GRACE = timedelta(days=schedule.WINDOW + 2)
PAYDAY_KEY = "payday_series_id"  # kv: seria przychodów będąca wypłatą użytkownika (dzień resetu)
CARD_DEBT_KEY = "forecast_card_debt"  # kv: czy odejmować zadłużenie karty (domyślnie nie)
PERIOD_PLAN_KEY = "period_plan"  # kv: limit dzienny z początku okresu (M21 E4)
PAST, NOW, NEXT = "past", "now", "next"  # stan tygodnia okresu
PIGGY_LABEL = "Do skarbonek"


@dataclass
class Balances:
    account: Decimal  # rachunek PLN: dostępne (ITAV), a bez niego zaksięgowane (ITBD)
    card_debt: Decimal  # karta: zadłużenie (ITBD), ujemne = nadpłata; bez karty 0
    eur: Decimal | None
    fetched_at: str  # najstarsza z migawek użytych do wyniku
    pending: Decimal = ZERO  # rachunki PLN: suma (ITBD − ITAV)⁺ = blokady jeszcze bez księgowania
    accounts: int = 1  # ile rachunków PLN weszło do sumy `account`


@dataclass(frozen=True)
class Event:
    day: date  # dzień w prognozie: termin serii, a spóźnione liczą się dziś
    due: schedule.Due | None  # None = faktura albo planowany przelew do skarbonek (M10 E1)
    amount: Decimal  # ze znakiem: wydatek ujemny, wpływ dodatni
    covered: bool = False  # wydatek serii pokryty saldem skarbonki — w prognozie 0
    held: bool = False  # wydatek serii już zdjęty z dostępnego salda przez bank — w prognozie 0
    bill: Bill | None = None  # nieopłacona faktura (M37 E5)

    @property
    def planned(self) -> Decimal:
        """Kwota wydatku także wtedy, gdy w prognozie liczy się jako 0 (pokryty, zdjęty z salda)."""
        if self.bill:
            return self.bill.amount
        return self.due.series.expected_amount if self.due else -self.amount

    @property
    def label(self) -> str:
        if self.bill:
            return f"Faktura {self.bill.label}"
        return self.due.series.name if self.due else PIGGY_LABEL

    @property
    def href(self) -> str:
        if self.bill:
            return "/faktury"
        return f"/recurring/{self.due.series.id}" if self.due else "/piggy"


@dataclass(frozen=True)
class Week:
    """Tydzień pon–nd okresu wypłaty (M21 E4), przycięty do okresu."""

    start: date
    end: date  # włącznie
    state: str  # PAST / NOW / NEXT
    spent: Decimal  # elastyczne; dla NEXT 0
    limit: Decimal | None  # PAST: plan okresu; NOW: wydane + reszta; NEXT: plan

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def left(self) -> Decimal | None:
        return None if self.limit is None else self.limit - self.spent

    @property
    def used(self) -> float:
        if not self.limit or self.limit <= 0:
            return 1.0 if self.spent > 0 else 0.0
        return min(1.0, float(self.spent / self.limit))

    @property
    def over(self) -> bool:
        return self.limit is not None and self.spent > self.limit


@dataclass
class Projection:
    payday: date | None
    payday_series: str | None
    horizon_end: date
    payday_series_id: int | None = None
    payday_manual: bool = False  # termin wypłaty wpisany ręcznie
    outflows: list[schedule.Due] = field(default_factory=list)
    inflows: list[schedule.Due] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)  # wydatki i wpływy chronologicznie
    days: list[tuple[date, Decimal]] = field(default_factory=list)  # saldo na koniec dnia
    at_payday: Decimal = ZERO
    low: Decimal = ZERO
    low_day: date | None = None
    piggy_out: Decimal = ZERO  # nieprzelane odłożenie do skarbonek w tym okresie (M10 E1)
    bills: list[Bill] = field(default_factory=list)  # faktury liczone w prognozie, jak `outflows`

    @property
    def bills_total(self) -> Decimal:
        return sum((b.amount for b in self.bills), ZERO)

    @property
    def series_out(self) -> Decimal:
        return sum((d.series.expected_amount for d in self.outflows), ZERO)

    @property
    def inflows_total(self) -> Decimal:
        return sum((d.series.expected_amount for d in self.inflows), ZERO)


@dataclass
class Forecast(Projection):
    balances: Balances | None = None
    free_now: Decimal = ZERO
    stale: bool = False
    buffer: Decimal = ZERO
    card_debt_included: bool = True
    safe_per_day: Decimal | None = (
        None  # dzienny limit Flex, przy którym dno = bufor; None bez dni Flex
    )
    days_left: int = 0  # dni od dziś do końca horyzontu
    period_start: date | None = None  # dzień ostatniej wypłaty (M21 E3); None bez wypłaty w księdze
    spent_since: Decimal = ZERO  # wydane elastyczne od `period_start` do dziś
    spent_year_ago: Decimal | None = None  # wydane elastyczne rok temu przez tyle samo dni (M32 E8)
    year_ago_days: int = 0  # ile dni okresu porównujemy (od dziś do `period_start` włącznie)
    weeks: list[Week] = field(default_factory=list)  # tygodnie okresu (M21 E4)
    plan_per_day: Decimal | None = None  # limit dzienny z początku okresu — miara minionych tygodni
    piggies: list[piggy.Status] = field(default_factory=list)  # stan skarbonek (M10 E1)
    piggies_from: date | None = None  # początek okresu, od którego liczy się „odłożone”

    @property
    def this_week(self) -> Week | None:
        return next((w for w in self.weeks if w.state == NOW), None)

    @property
    def period_elapsed(self) -> float:
        """Część okresu od ostatniej wypłaty do następnej, która minęła (z dzisiejszym dniem)."""
        if self.period_start is None or self.payday is None:
            return 0.0
        total = (self.payday - self.period_start).days
        return min(1.0, (total - self.days_left) / total) if total > 0 else 1.0

    @property
    def below_buffer(self) -> bool:
        return self.low < self.buffer

    @property
    def shortfall(self) -> Decimal:
        return max(self.buffer - self.low, ZERO)

    @property
    def yoy_delta(self) -> Decimal | None:
        """Wydane od wypłaty minus wydane tyle samo dni okresu sprzed roku; None bez historii."""
        if self.spent_year_ago is None:
            return None
        return self.spent_since - self.spent_year_ago

    @property
    def yoy_pct(self) -> int | None:
        delta = self.yoy_delta
        if delta is None or not self.spent_year_ago:
            return None
        return round(delta / self.spent_year_ago * 100)


def payday_series_id(conn: sqlite3.Connection) -> int | None:
    value = db.kv_get(conn, PAYDAY_KEY)
    return value if isinstance(value, int) else None


def include_card_debt(conn: sqlite3.Connection) -> bool:
    return db.kv_get(conn, CARD_DEBT_KEY) is True


def read_balances(conn: sqlite3.Connection) -> Balances | None:
    """Salda z ostatnich migawek; None, gdy żaden rachunek budżetowy PLN nie ma żadnej."""
    accounts = {
        kind: conn.execute(
            "SELECT id FROM account WHERE kind = ? AND currency = ? ORDER BY id", (kind, cur)
        ).fetchone()
        for kind, cur in (("card", "PLN"), ("fx", "EUR"))
    }
    current = conn.execute(
        "SELECT id FROM account WHERE kind = 'current' AND currency = 'PLN' "
        "AND include_in_budget = 1 ORDER BY id"
    ).fetchall()
    account, pending, fetched, used = ZERO, ZERO, [], 0
    for row in current:  # rachunek bez migawki jest pomijany, nie zeruje pozostałych
        snaps = ledger.latest_balances(conn, row["id"])
        main = snaps.get("ITAV") or snaps.get("ITBD")
        if main is None:
            continue
        account += Decimal(main["amount"])
        booked = snaps.get("ITBD")
        if booked:
            pending += max(Decimal(booked["amount"]) - Decimal(main["amount"]), ZERO)
        fetched.append(main["fetched_at"])
        used += 1
    if not used:
        return None
    card_debt = ZERO
    if accounts["card"]:
        snaps = ledger.latest_balances(conn, accounts["card"]["id"])
        debt = snaps.get("ITBD")
        if debt is not None:
            available = snaps.get("ITAV")
            itav = Decimal(available["amount"]) if available else None
            limit = card.get_limit(conn)
            card_debt = card.debt_from(Decimal(debt["amount"]), itav, limit)
            if card_debt < ZERO and card.suspect_limit(conn, date.today(), itav, limit):
                card_debt = ZERO  # nadpłata bez wpływów = zaniżony limit, nie zwrot
            fetched.append(debt["fetched_at"])
            if available:
                fetched.append(available["fetched_at"])
    eur = None
    if accounts["fx"]:
        row = ledger.latest_balances(conn, accounts["fx"]["id"])
        found = row.get("ITAV") or row.get("ITBD")
        eur = Decimal(found["amount"]) if found else None
    return Balances(account, card_debt, eur, min(fetched), pending, used)


def safe_per_day(
    days: Sequence[tuple[date, Decimal]], today: date, buffer: Decimal = ZERO
) -> Decimal | None:
    """Ile można wydawać dziennie z puli Flex, żeby saldo nigdy nie spadło poniżej bufora: dla
    każdego dnia `d` po dzisiejszym `(saldo − bufor) / dni do d`, a najostrzejszy dzień rządzi.
    Ujemny wynik = same serie przekraczają wolne środki; None, gdy nie ma dni Flex (horyzont
    kończy się dziś)."""
    limits = [(balance - buffer) / (day - today).days for day, balance in days if day > today]
    if not limits:
        return None
    return min(limits).quantize(money.CENT, rounding=ROUND_FLOOR)


def _is_payday_candidate(d: schedule.Due, today: date) -> bool:
    """Oczekiwany wpływ po dzisiejszym dniu; spóźniony nie wiadomo, kiedy dotrze."""
    return (
        d.due is not None
        and _counts_as_inflow(d, today)
        and d.status == schedule.EXPECTED
        and d.due > today
    )


def _counts_as_inflow(d: schedule.Due, today: date) -> bool:
    """Wpływ wchodzący do salda: oczekiwany (także do `schedule.WINDOW` dni po terminie) albo
    spóźniony nie dłużej niż karencja."""
    if d.series.direction != "in" or d.due is None:
        return False
    if d.status == schedule.EXPECTED:
        return True
    return d.status == schedule.LATE and today - d.due <= LATE_INFLOW_GRACE


def _held_dues(
    dues: Sequence[schedule.Due], pending: Decimal, as_of: date
) -> tuple[list[schedule.Due], Decimal]:
    """Terminy wydatkowe zdjęte już z salda (patrz `held`) i reszta `pending` po nich."""
    out: list[schedule.Due] = []
    left = pending
    for d in sorted(dues, key=lambda d: (d.due or as_of, d.series.name)):
        if (
            d.series.direction == "out"
            and d.status in (schedule.EXPECTED, schedule.LATE)
            and d.due is not None
            and d.due <= as_of
            and d.series.expected_amount <= left
        ):
            out.append(d)
            left -= d.series.expected_amount
    return out, left


def held(
    dues: Sequence[schedule.Due], pending: Decimal, as_of: date
) -> frozenset[tuple[int, date | None]]:
    """Terminy wydatkowe (seria, termin), które bank już zdjął z dostępnego salda, a jeszcze
    ich nie zaksięgował:
    termin nie później niż w dniu migawki, a kwota mieści się w `pending` (ITBD − ITAV, reszta
    to autoryzacje kartą). Kolejno wg terminów; taka, która się nie mieści, zostaje w prognozie."""
    return frozenset((d.series.id, d.due) for d in _held_dues(dues, pending, as_of)[0])


def held_bills(
    bills: Sequence[Bill],
    dues: Sequence[schedule.Due],
    pending: Decimal,
    as_of: date,
    estimates: Mapping[int, date] | None = None,
) -> frozenset[int]:
    """Faktury już zdjęte z salda: jak `held`, w tym, co z `pending` zostało po seriach z `dues`.
    Faktura bez terminu nie jest brana, tak samo z terminem starszym niż `schedule.MATCH_DAYS` dni.
    `estimates` (faktura → termin zastąpionego szacunku serii): wcześniejszy z obu terminów
    wystarcza, by uznać fakturę za zapłaconą przed terminem."""
    left = _held_dues(dues, pending, as_of)[1]
    out: set[int] = set()
    estimates = estimates or {}
    oldest = as_of - timedelta(days=schedule.MATCH_DAYS)
    dated = [
        (b.due_on, b.invoice_id, b)
        for b in bills
        if b.due_on
        and b.due_on >= oldest
        and min(b.due_on, estimates.get(b.invoice_id, b.due_on)) <= as_of
    ]
    for _, invoice_id, b in sorted(dated, key=lambda p: p[:2]):
        if b.amount <= left:
            out.add(invoice_id)
            left -= b.amount
    return frozenset(out)


def replace_estimates(
    dues: Sequence[schedule.Due], bills: Sequence[Bill], vendors: Mapping[int, str]
) -> tuple[list[schedule.Due], dict[int, schedule.Due]]:
    """Faktura z terminem zastępuje szacunek: najbliższy jej terminu (do `schedule.MATCH_DAYS` dni)
    oczekiwany albo spóźniony termin serii wydatkowej jej dostawcy (`vendors`: seria → źródło).
    Przy kilku seriach dostawcy faktura woli tę, której żadna wcześniejsza nie zastąpiła.
    Zwraca pozostałe terminy i mapę: faktura → zastąpiony termin. Kilka faktur może trafić w ten
    sam termin — znika raz."""
    gone: set[int] = set()  # pozycje w `dues`
    replaced: dict[int, schedule.Due] = {}
    for b in bills:
        if b.due_on is None:
            continue
        used = {d.series.id for d in replaced.values()}
        near = [
            (d.series.id in used, abs((d.due - b.due_on).days), d.due, d.series.name, i)
            for i, d in enumerate(dues)
            if d.series.direction == "out"
            and d.status in (schedule.EXPECTED, schedule.LATE)
            and d.due is not None
            and vendors.get(d.series.id) == b.source
            and abs((d.due - b.due_on).days) <= schedule.MATCH_DAYS
        ]
        if near:
            i = min(near)[-1]
            gone.add(i)
            replaced[b.invoice_id] = dues[i]
    return [d for i, d in enumerate(dues) if i not in gone], replaced


def _cover_bills(
    bills: Sequence[Bill], replaced: Mapping[int, schedule.Due], saved: Mapping[int, Decimal]
) -> tuple[list[Bill], frozenset[int]]:
    """Faktury zastępujące terminy serii pokrytych skarbonką (`saved`: seria → saldo skarbonek)
    płaci skarbonka w kolejności `bills`, do wyczerpania salda. Zwraca faktury (częściowo pokryta
    z kwotą = reszta) i id pokrytych w całości."""
    left = dict(saved)
    out: list[Bill] = []
    covered: set[int] = set()
    for b in bills:
        d = replaced.get(b.invoice_id)
        if d is not None and d.series.id in left:
            sid = d.series.id
            if b.amount <= left[sid]:
                covered.add(b.invoice_id)
                left[sid] -= b.amount
            else:
                b = replace(b, amount=b.amount - left[sid])
                left[sid] = ZERO
        out.append(b)
    return out, frozenset(covered)


def project(
    *,
    free_now: Decimal,
    today: date,
    dues: Sequence[schedule.Due],
    payday_id: int | None = None,
    piggy_out: Decimal = ZERO,
    covered: frozenset[int] = frozenset(),
    held: frozenset[tuple[int, date | None]] = frozenset(),
    bills: Sequence[Bill] = (),
    covered_bills: frozenset[int] = frozenset(),
    held_bills: frozenset[int] = frozenset(),
) -> Projection:
    """Saldo dzień po dniu od dziś do dnia wypłaty (czysta logika). Wypłata to termin serii
    `payday_id`, a gdy jej nie ma — seria wpływowa o największej kwocie. `piggy_out` schodzi
    dziś (przelew do skarbonek), a wydatki serii z `covered` płaci skarbonka (w prognozie 0);
    terminy z `held` bank już odjął od dostępnego salda (też 0). Faktury (`bills`) schodzą
    w terminie, zaległe i bez terminu dziś; `covered_bills` i `held_bills` jak wyżej, po id faktury.
    Szacunki zastąpione fakturami wołający usuwa z `dues` (`replace_estimates`)."""
    live = [
        (max(d.due, today), d)
        for d in dues
        if d.due is not None and d.status in (schedule.EXPECTED, schedule.LATE)
    ]
    paydays = [(day, d) for day, d in live if _is_payday_candidate(d, today)]
    own = [p for p in paydays if p[1].series.id == payday_id]
    first = min(
        own or paydays,
        key=lambda p: (-p[1].series.expected_amount, p[0], p[1].series.name),
        default=None,
    )
    end = first[0] if first else card.last_day(today)
    result = Projection(
        first[0] if first else None,
        first[1].series.name if first else None,
        end,
        first[1].series.id if first else None,
        first[1].manual if first else False,
    )
    out = sorted(
        ((day, d) for day, d in live if d.series.direction == "out" and day <= end),
        key=lambda p: p[0],
    )
    first_due = first[1] if first else None
    inflows = sorted(
        (
            p
            for p in live
            if _counts_as_inflow(p[1], today) and p[0] <= end and p[1] is not first_due
        ),
        key=lambda p: p[0],
    )
    # skarbonka pokrywa jeden termin serii (najwcześniejszy), bank — te, które zdjął z salda
    first_of = {d.series.id: d for _, d in reversed(out)}
    paid_by_piggy = {id(d) for sid, d in first_of.items() if sid in covered}
    taken_by_bank = {id(d) for _, d in out if (d.series.id, d.due) in held}
    result.outflows = [d for _, d in out if id(d) not in paid_by_piggy | taken_by_bank]
    result.inflows = [d for _, d in inflows]
    due_bills = sorted(
        ((max(b.due_on or today, today), b) for b in bills),
        key=lambda p: (p[0], p[1].due_on or today, p[1].invoice_id),
    )
    due_bills = [p for p in due_bills if p[0] <= end]
    result.bills = [b for _, b in due_bills if b.invoice_id not in covered_bills | held_bills]
    result.piggy_out = piggy_out
    result.events = sorted(
        [
            Event(day, d, ZERO, True)
            if id(d) in paid_by_piggy
            else Event(day, d, ZERO, held=True)
            if id(d) in taken_by_bank
            else Event(day, d, -d.series.expected_amount)
            for day, d in out
        ]
        + [Event(day, d, d.series.expected_amount) for day, d in inflows]
        + [
            Event(
                day,
                None,
                ZERO if b.invoice_id in covered_bills | held_bills else -b.amount,
                b.invoice_id in covered_bills,
                b.invoice_id in held_bills,
                b,
            )
            for day, b in due_bills
        ]
        + ([Event(today, None, -piggy_out)] if piggy_out > 0 else []),
        key=lambda e: (e.day, e.amount > 0, e.label),
    )
    delta: defaultdict[date, Decimal] = defaultdict(Decimal)
    for e in result.events:
        delta[e.day] += e.amount
    balance, day = free_now, today
    while day <= end:
        balance += delta[day]
        result.days.append((day, balance.quantize(money.CENT)))
        day += timedelta(days=1)
    result.at_payday = result.days[-1][1]
    result.low_day, result.low = min(result.days, key=lambda p: (p[1], p[0]))
    return result


def _dues(
    snap: Snapshot, today: date, mv: schedule.MonthView, payday_id: int | None
) -> list[schedule.Due]:
    """Zaległe z poprzedniego miesiąca, terminy bieżącego (już policzone dla Podsumowania) i,
    dopóki nie ma wypłaty, kolejnych miesięcy."""
    rows, month = schedule.carried(snap, today) + mv.rows, mv.month
    for _ in range(EXTRA_MONTHS):
        if any(_is_payday_candidate(d, today) and payday_id in (None, d.series.id) for d in rows):
            break
        month = add_months(month, 1)
        rows += schedule.for_month(snap, month, today).rows
    return rows


def for_today(
    snap: Snapshot, today: date, now: datetime, buffer: Decimal = ZERO
) -> Forecast | None:
    """Prognoza z ustawieniami zapisanymi w `kv` (wypłata, zadłużenie karty) — dla dzwonka i encji;
    Podsumowanie woła `build` z już policzonym `mv`."""
    first = month_start(today)
    return build(
        snap,
        today,
        now,
        schedule.for_month(snap, first, today),
        buffer,
        payday_series_id(snap.conn),
        include_card_debt(snap.conn),
    )


class ForecastMemo:
    """Ostatnia prognoza z sygnaturą bazy, dnia i bufora — dzwonek liczy się na każdej stronie,
    a prognoza (salda + terminy serii) zmienia się dopiero po zapisie w bazie."""

    def __init__(self) -> None:
        self._key: tuple[object, ...] | None = None
        self._value: Forecast | None = None

    def get(self, snap: Snapshot, today: date, now: datetime, buffer: Decimal) -> Forecast | None:
        key = (snap.signature(), today, buffer)
        if key != self._key or snap.conn.in_transaction:
            self._value = for_today(snap, today, now, buffer)
            if not snap.conn.in_transaction:
                self._key = key
        return self._value


def build(
    snap: Snapshot,
    today: date,
    now: datetime,
    mv: schedule.MonthView,
    buffer: Decimal = ZERO,
    payday_id: int | None = None,
    card_debt_included: bool = True,
) -> Forecast | None:
    """Prognoza z bazy dla bieżącego miesiąca (`mv` — już policzone przez Podsumowanie);
    None, gdy rachunek PLN nie ma jeszcze żadnej migawki salda."""
    balances = read_balances(snap.conn)
    if balances is None:
        return None
    if not any(d.series.id == payday_id and d.series.direction == "in" for d in mv.rows):
        payday_id = None  # seria zakończona, usunięta albo nie przychodowa
    free_now = balances.account - (balances.card_debt if card_debt_included else ZERO)
    start = last_payday(snap, payday_id, today)
    piggies_from = start or month_start(today)
    piggies = piggy.statuses(snap, today, piggies_from)
    dues = _dues(snap, today, mv, payday_id)
    covered = frozenset(
        s.piggy.series_id
        for s in piggies
        if s.piggy.series_id is not None and s.target and s.balance >= s.target
    )
    as_of = datetime.fromisoformat(balances.fetched_at).astimezone(now.tzinfo).date()
    bills = invoice_link.unpaid(snap.conn)
    replaced: dict[int, schedule.Due] = {}
    if bills:
        dues, replaced = replace_estimates(dues, bills, invoice_link.vendor_series(snap))
    saved = {
        sid: max(sum((s.balance for s in piggies if s.piggy.series_id == sid), ZERO), ZERO)
        for sid in covered
    }
    bills, covered_bills = _cover_bills(bills, replaced, saved)
    uncovered = [d for d in dues if d.series.id not in covered]
    p = project(
        free_now=free_now,
        today=today,
        dues=dues,
        payday_id=payday_id,
        piggy_out=piggy.total_to_transfer(piggies),
        # skarbonka wydana na fakturę nie płaci już następnego terminu tej serii
        covered=covered - {d.series.id for d in replaced.values()},
        held=held(uncovered, balances.pending, as_of),
        bills=bills,
        covered_bills=covered_bills,
        held_bills=held_bills(
            [b for b in bills if b.invoice_id not in covered_bills],
            uncovered,
            balances.pending,
            as_of,
            {i: d.due for i, d in replaced.items() if d.due},
        ),
    )
    if p.payday_series_id != payday_id:
        start = last_payday(snap, p.payday_series_id, today)
    safe = safe_per_day(p.days, today, buffer)
    week_list: list[Week] = []
    plan: Decimal | None = None
    spent_since = ZERO
    spent_year_ago: Decimal | None = None
    year_ago_days = 0
    if start is not None:
        skip = flex.pool_series(snap).skip  # raz na prognozę, nie na każdy tydzień
        if p.payday is not None:
            plan = period_plan(snap.conn, start, safe)
            week_list = weeks(
                start,
                p.payday,
                today,
                lambda a, b: flex.spent_between(snap, a, b, skip),
                plan,
                safe,
            )
            # minione i bieżący tydzień pokrywają dokładnie [start, jutro)
            spent_since = sum((w.spent for w in week_list), ZERO)
        else:
            spent_since = flex.spent_between(snap, start, today + timedelta(days=1), skip)
        year_ago_days = (today - start).days + 1
        payday_then = last_payday(snap, p.payday_series_id, same_day_year_before(start))
        spent_year_ago = flex.spent_year_ago(snap, payday_then, year_ago_days, skip)
    return Forecast(
        **vars(p),
        balances=balances,
        free_now=free_now,
        stale=now - datetime.fromisoformat(balances.fetched_at) > STALE_AFTER,
        buffer=buffer,
        card_debt_included=card_debt_included,
        safe_per_day=safe,
        days_left=(p.horizon_end - today).days,
        period_start=start,
        spent_since=spent_since,
        spent_year_ago=spent_year_ago,
        year_ago_days=year_ago_days,
        weeks=week_list,
        plan_per_day=plan,
        piggies=piggies,
        piggies_from=piggies_from,
    )


def period_plan(conn: sqlite3.Connection, start: date, safe: Decimal | None) -> Decimal | None:
    """Limit dzienny zapamiętany przy pierwszej prognozie okresu zaczętego `start` — miara dla
    minionych tygodni; nowy okres nadpisuje wpis. Bez wpisu (np. w transakcji) — `safe`."""
    stored = db.kv_get(conn, PERIOD_PLAN_KEY)
    if isinstance(stored, dict) and stored.get("start") == start.isoformat():
        return Decimal(stored["per_day"])
    if safe is not None and not conn.in_transaction:
        db.kv_set(conn, PERIOD_PLAN_KEY, {"start": start.isoformat(), "per_day": str(safe)})
    return safe


def weeks(
    start: date,
    payday: date,
    today: date,
    spent: Callable[[date, date], Decimal],
    plan: Decimal | None,
    safe: Decimal | None,
) -> list[Week]:
    """Tygodnie pon–nd okresu [`start`, `payday`) (czysta logika; `spent(a, b)` = wydane w [a, b)).
    `start` to dzień ostatniej wypłaty, `payday` — następnej. Dzień wypłaty otwiera nowy okres:
    wydatki z rana tego dnia liczą się do niego (tak jak w porównaniu r/r i bez znanej wypłaty).
    Minione mierzy limit z początku okresu (`plan`), a bieżący i przyszłe — dzisiejszy `safe`
    od jutra (dzisiejsze wydatki są już w saldzie), więc przekroczenie obniża kolejne tygodnie."""
    plan_day = None if plan is None else max(plan, ZERO)
    safe_day = None if safe is None else max(safe, ZERO)
    result: list[Week] = []
    ws = start
    last = payday - timedelta(days=1)
    while ws <= last:
        we = min(ws + timedelta(days=6 - ws.weekday()), last)
        days = (we - ws).days + 1
        if we < today:
            limit = None if plan_day is None else plan_day * days
            result.append(Week(ws, we, PAST, spent(ws, we + timedelta(days=1)), limit))
        elif ws <= today:
            done = spent(ws, today + timedelta(days=1))
            limit = None if safe_day is None else done + safe_day * (we - today).days
            result.append(Week(ws, we, NOW, done, limit))
        else:
            result.append(Week(ws, we, NEXT, ZERO, None if safe_day is None else safe_day * days))
        ws = we + timedelta(days=1)
    return result


def last_payday(snap: Snapshot, series_id: int | None, today: date) -> date | None:
    """Dzień ostatniego wpływu serii wypłaty do dziś — początek bieżącego okresu."""
    if series_id is None:
        return None
    days = [t.day for t in snap.members().get(series_id, []) if t.day <= today]
    return max(days, default=None)
