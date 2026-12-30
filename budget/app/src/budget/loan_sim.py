"""Kalkulator scenariuszy kredytu (M9 E3a, decyzja 28): nadpłata, zmiana WIBOR i marży,
porównanie z oszczędnościami.

Porównanie na koniec horyzontu: obie opcje wydają co miesiąc tyle samo gotówki (rata z harmonogramu
bazowego + nadpłata miesięczna), a kwota nadpłaty dziś trafia do kredytu albo na konto. Opcja
„nadpłata” odkłada na konto to, co kredyt zabiera mniej (niższa rata, spłata przed terminem);
opcja „oszczędności” spłaca kredyt wg bazowego harmonogramu. Wynik = (saldo konta − kapitał
kredytu) pierwszej opcji minus drugiej; konto liczone odsetkami netto (Belka) jak w `savings`.
"""

from __future__ import annotations

import calendar
import logging
import sqlite3
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from budget import loan, loan_bank, money, savings, wibor
from budget.ledger import transaction
from budget.loan import Installment, Loan, Scenario
from budget.spending import add_months, shift_months

log = logging.getLogger(__name__)

ZERO = money.ZERO
STEPS = (
    Decimal(1),
    Decimal("0.5"),
    Decimal("0.25"),
)  # dozwolone kroki WIBOR w tabeli wariantów, p.p.


@dataclass(frozen=True)
class Outcome:
    rows: list[Installment]

    @property
    def installment(self) -> Decimal:
        return self.rows[0].payment if self.rows else ZERO

    @property
    def payoff(self) -> date | None:
        return self.rows[-1].day if self.rows else None

    @property
    def interest(self) -> Decimal:
        return sum((r.interest for r in self.rows), ZERO)


@dataclass(frozen=True)
class Result:
    base: Outcome  # tylko zmiany stóp, bez nadpłaty
    scen: Outcome
    horizon_end: date
    loan_rate: Decimal  # stopa kredytu dziś w scenariuszu, % rocznie
    savings_gross: Decimal  # efektywna stopa konta dla kwoty nadpłaty, % rocznie
    wealth_overpay: Decimal
    wealth_save: Decimal

    @property
    def savings_net(self) -> Decimal:
        return self.savings_gross * (1 - savings.BELKA)

    @property
    def interest_saved(self) -> Decimal:
        return self.base.interest - self.scen.interest

    @property
    def gain(self) -> Decimal:
        """Plus: nadpłata wychodzi lepiej niż oszczędności; minus: odwrotnie."""
        return self.wealth_overpay - self.wealth_save


def account_for(
    real: savings.Account | None, rate: Decimal | None = None, always_promo: bool = False
) -> savings.Account:
    """Konto do porównania: wpisana stopa (bez promocji), konto z promocją do jej końca albo
    — z `always_promo` — przez cały horyzont (do limitu kwoty), albo konto bez stóp (0%)."""
    if rate is not None or real is None:
        return savings.Account(0, "", "", ZERO, date.min, base_rate=rate)
    if always_promo and real.promo_rate is not None:
        limit = real.promo_limit or savings.PROMO_FUNDS_MAX
        return replace(real, promo_until=date.max, promo_limit=limit)
    return real


def _horizon(today: date, months: int) -> date:
    """Ten sam dzień miesiąca `months` miesięcy później (przycięty do długości miesiąca)."""
    first = add_months(today, months)
    return first.replace(day=min(today.day, calendar.monthrange(first.year, first.month)[1]))


def _start(lo: Loan, today: date) -> tuple[Decimal, date, Installment | None]:
    """Kapitał dziś, dzień ostatniej raty do dziś i rata bazowa (ziarno) najbliższa po dziś."""
    rows = loan.schedule(lo)
    done = [r for r in rows if r.day <= today]
    k = len(done)
    return (
        done[-1].balance if done else lo.principal,
        done[-1].day if done else lo.principal_date,
        rows[k] if k < len(rows) else None,
    )


@dataclass(frozen=True)
class Forecast:
    """Rata po zmianie oprocentowania przy stawce `wibor` (wskaźnik `index`) z `quote_day`."""

    reset: date  # dzień zmiany oprocentowania (przyszły albo już miniony, gdy kredyt nieaktualny)
    wibor: Decimal
    quote_day: date
    final: bool  # dzień ustalenia stawki już minął — to nie prognoza, tylko stawka banku
    rate: Decimal  # oprocentowanie po zmianie, % rocznie
    installment: Decimal  # pierwsza rata po zmianie
    current: Decimal  # ta sama rata po dotychczasowej stopie
    index: str  # klucz `loan.INDEXES`

    @property
    def delta(self) -> Decimal:
        return self.installment - self.current

    @property
    def fixing(self) -> date:
        return wibor.fixing_day(self.reset, self.index)


def _after_reset(
    conn: sqlite3.Connection,
    lo: Loan,
    today: date,
    quote: tuple[date, Decimal],
    reset: date,
    final: bool,
) -> Forecast | None:
    """Raty kredytu przy nowej stawce od `reset`; None, gdy kredyt jest już spłacony."""
    balance, prev, seed = _start(lo, today)
    scen = Scenario(wibor_delta=quote[1] - lo.reference_rate, wibor_from=reset)
    rows = loan.run(lo, balance, prev, today, scen, seed)
    before = loan.run(lo, balance, prev, today, None, seed)
    # POLSTR 1M: nowa stopa liczy okres zaczęty od `reset`; rata płacona w tym dniu ma jeszcze starą
    starts = [prev, *(r.day for r in rows)] if lo.reference_index == "POLSTR1M" else None
    new = next((r for i, r in enumerate(rows) if (starts[i] if starts else r.day) >= reset), None)
    if new is None:
        return None
    # punkt odniesienia: ta sama rata po starej stopie, z harmonogramu banku, gdy obowiązuje
    old = {r.day.replace(day=1): r.payment for r in [*before, *loan_bank.effective(conn, lo)]}
    current = old.get(new.day.replace(day=1))
    if current is None:  # po starej stawce kredyt byłby już spłacony
        return None
    return Forecast(
        reset, quote[1], quote[0], final, loan.trim_rate(lo.rate + quote[1] - lo.reference_rate),
        new.payment, current, lo.reference_index,
    )  # fmt: skip


def reset_dates(lo: Loan, today: date) -> tuple[date | None, date]:
    """Ostatnia i następna zmiana oprocentowania kredytu z datą zmiany. POLSTR 1M z datą w
    przyszłości: to pierwsza zmiana, wcześniejszej nie było."""
    anchor = lo.rate_reset_date
    assert anchor is not None
    if lo.reference_index == "POLSTR1M" and anchor > today:
        return None, anchor
    return loan.resets(anchor, today, lo.reset_months)


def _fixed(
    conn: sqlite3.Connection, index: str, reset: date, today: date
) -> tuple[date, Decimal] | None:
    """Notowanie ustalające stawkę zmiany w dniu `reset`: z dnia fixingu, a gdy ten dzień już minął
    — także najwyżej `LOOKBACK` dni starsze (święto). POLSTR 1M zmienia się co dzień, więc starsze
    liczy się dopiero, gdy jest już notowanie późniejsze niż dzień fixingu (inaczej to może być
    nieudany odczyt, a nie święto) i ostatni odczyt się udał. None: stawka jeszcze nieznana."""
    day = wibor.fixing_day(reset, index)
    quote = wibor.at(conn, index, day)
    if quote is None or quote[0] == day:
        return quote
    if today <= day or (day - quote[0]).days > wibor.LOOKBACK:
        return None
    if index == "POLSTR1M" and (wibor.error(conn, index) or max(wibor.quotes(conn, index)) <= day):
        return None
    return quote


def pending(conn: sqlite3.Connection, lo: Loan, today: date) -> Forecast | None:
    """Zmiana oprocentowania, która już była, a kredyt w panelu jej nie uwzględnia: stawka z dnia
    ustalenia inna niż wskaźnik w kredycie i kredyt wpisany przed zmianą (`principal_date`)."""
    if lo.rate_reset_date is None:
        return None
    reset = reset_dates(lo, today)[0]
    if reset is None:
        return None
    quote = _fixed(conn, lo.reference_index, reset, today)
    if quote is None or quote[1] == lo.reference_rate or lo.principal_date >= reset:
        return None
    return _after_reset(conn, lo, today, quote, reset, True)


def due_resets(lo: Loan, today: date) -> list[date]:
    """Dni zmiany stopy po `principal_date` do `today` włącznie, które add-on przelicza sam
    (tylko POLSTR 1M); przed `rate_reset_date` zmian nie było."""
    if not lo.auto_reprice:
        return []
    anchor = lo.rate_reset_date
    assert anchor is not None
    out, k = [], 0
    while (day := shift_months(anchor, k * lo.reset_months)) <= today:
        if day > lo.principal_date:
            out.append(day)
        k += 1
    return out


def unapplied_reset(conn: sqlite3.Connection, lo: Loan, today: date) -> bool:
    """Czy któraś rata do `today` powinna już mieć nową stopę, a kredyt jeszcze jej nie ma."""
    rows = loan.schedule(lo)
    paid = max((r.day for r in rows if r.day <= today), default=None)
    if paid is None:
        return False
    if not lo.auto_reprice:
        last = None if lo.rate_reset_date is None else reset_dates(lo, today)[0]
        if last is None or not lo.principal_date < last <= paid:
            return False
        quote = _fixed(conn, lo.reference_index, last, today)
        return quote is None or quote[1] != lo.reference_rate
    done = {r.reset for r in loan.reprices(conn, lo.id)}  # cofnięte ręcznie nie wraca
    for reset in due_resets(lo, today):
        # POLSTR 1M: rata płacona w dniu zmiany ma jeszcze starą stopę
        # zmiany sprzed pierwszej raty `reprice` pomija
        if rows[0].day <= reset < paid and reset not in done:
            quote = _fixed(conn, lo.reference_index, reset, today)
            if quote is None or quote[1] != lo.reference_rate:
                return True
    return False


def next_reprice(lo: Loan, today: date) -> date | None:
    """Najbliższy dzień zmiany, po którym add-on przeliczy kredyt (dziś włącznie); None: kredyt
    nie jest przeliczany albo nie ma już po nim rat."""
    if not lo.auto_reprice:
        return None
    last, upcoming = reset_dates(lo, today)
    day = last if last == today and today > lo.principal_date else upcoming
    return day if day < lo.last_payment_date else None


def reprice(conn: sqlite3.Connection, today: date) -> bool:
    """Przelicza kredyty po zmianach stopy z ustaloną stawką (M41 E3b), po kolei. Zmiana już raz
    przeliczona nie wraca (ręczne cofnięcie zostaje). Zmiana przed pierwszą ratą harmonogramu
    jest pomijana. Bez notowania albo bez raty zamykającej okres w dniu zmiany zostaje ręczna
    korekta. True: coś przeliczono."""
    changed = False
    for first in loan.all_loans(conn):
        done = {r.reset for r in loan.reprices(conn, first.id)}
        for reset in due_resets(first, today):
            if reset in done:
                continue
            lo = loan.get(conn, first.id)  # po wcześniejszych przeliczeniach
            rows = loan.schedule(lo)
            if rows and reset < rows[0].day:
                log.warning("Kredyt %s: zmiana %s przed pierwszą ratą, pomijam", lo.id, reset)
                continue
            quote = _fixed(conn, lo.reference_index, reset, today)
            if quote is None:
                break
            if quote[1] == lo.reference_rate:
                continue
            paid = next((r for r in rows if r.day == reset), None)
            if paid is None:
                log.warning("Kredyt %s: brak raty w dniu zmiany %s", lo.id, reset)
                break
            if paid.balance <= ZERO:
                break
            with transaction(conn):
                loan.record_reprice(conn, lo, paid, quote[0], quote[1])
            changed = True
    return changed


@dataclass(frozen=True)
class Repriced:
    """Świeże automatyczne przeliczenie — do dzwonka."""

    reset: date
    quote: Decimal
    quote_day: date
    rate: Decimal  # oprocentowanie po zmianie, % rocznie
    installment: Decimal  # pierwsza rata po przeliczeniu
    previous: Decimal  # rata zapłacona w dniu zmiany
    index: str


def repriced(conn: sqlite3.Connection, lo: Loan, today: date, days: int) -> Repriced | None:
    """Ostatnie przeliczenie kredytu, gdy zmiana była najwyżej `days` dni temu i nie została
    cofnięta."""
    last = next(reversed(loan.reprices(conn, lo.id)), None)
    if last is None or last.reset > lo.principal_date or not 0 <= (today - last.reset).days <= days:
        return None
    rows = loan.schedule(lo)
    if not rows:
        return None
    return Repriced(
        last.reset, last.rate, last.quote_day, loan.trim_rate(last.rate + lo.margin),
        rows[0].payment, last.paid.payment, lo.reference_index,
    )  # fmt: skip


def _recent_reset(lo: Loan, today: date, days: int) -> date | None:
    """Ostatnia zmiana stopy kredytu POLSTR 1M sprzed najwyżej `days` dni, po której są jeszcze
    raty."""
    if not lo.auto_reprice:
        return None
    reset = reset_dates(lo, today)[0]
    if reset is None or (today - reset).days > days or reset >= lo.last_payment_date:
        return None
    return reset


def awaiting_quote(conn: sqlite3.Connection, lo: Loan, today: date, days: int) -> bool:
    """Świeża zmiana stopy czeka na notowanie: nieprzeliczona i bez ustalonej stawki."""
    reset = _recent_reset(lo, today, days)
    return (
        reset is not None
        and reset > lo.principal_date
        and all(r.reset != reset for r in loan.reprices(conn, lo.id))
        and _fixed(conn, lo.reference_index, reset, today) is None
    )


def rate_effect(lo: Loan, day: date, old: Decimal, new: Decimal) -> Decimal | None:
    """O ile zmienia się pierwsza rata po `day`, gdy wskaźnik `old` zastąpi `new`: ta sama rata
    policzona obiema stawkami (nie różnica wobec raty zapłaconej, bo ta bywa łamana)."""
    paid = [r for r in loan.schedule(lo) if r.day <= day]
    base = replace(lo, installment=None)
    if paid:
        base = replace(base, principal=paid[-1].balance, principal_date=paid[-1].day)
    before, after = (loan.schedule(replace(base, reference_rate=x)) for x in (old, new))
    return after[0].payment - before[0].payment if before and after else None


@dataclass(frozen=True)
class RateDay:
    """Stan po zmianie stopy — do pusha w dniu raty."""

    reset: date
    quote: Decimal
    quote_day: date
    previous: Decimal  # wskaźnik przed zmianą
    next: Installment  # pierwsza rata po dniu zmiany
    effect: Decimal  # o ile zmieniła ją nowa stawka, zł


def rate_day(conn: sqlite3.Connection, lo: Loan, today: date, days: int) -> RateDay | None:
    """Ostatnia zmiana stopy sprzed najwyżej `days` dni: przeliczona (i niecofnięta) albo z tą
    samą stawką co w kredycie."""
    reset = _recent_reset(lo, today, days)
    if reset is None:
        return None
    done = next((r for r in reversed(loan.reprices(conn, lo.id)) if r.reset == reset), None)
    if done is not None:
        if reset > lo.principal_date:
            return None
        quote, previous = (done.quote_day, done.rate), done.old_rate
    else:
        fixed = _fixed(conn, lo.reference_index, reset, today)
        if fixed is None or fixed[1] != lo.reference_rate or reset <= lo.principal_date:
            return None
        quote, previous = fixed, lo.reference_rate
    following = next((r for r in loan.schedule(lo) if r.day > reset), None)
    effect = rate_effect(lo, reset, previous, quote[1])
    if following is None or effect is None:
        return None
    return RateDay(reset, quote[1], quote[0], previous, following, effect)


@dataclass(frozen=True)
class Move:
    """Wskaźnik w trakcie okresu odbiegł od stawki kredytu o co najmniej próg."""

    reset: date  # następny dzień zmiany
    quote: Decimal
    quote_day: date
    diff: Decimal  # notowanie minus stawka kredytu, p.p.
    step: int  # pełne wielokrotności progu
    effect: Decimal  # zmiana raty, gdyby tak zostało do `reset`, zł


def move(
    conn: sqlite3.Connection, lo: Loan, today: date, threshold: Decimal, days: int
) -> Move | None:
    """Duża zmiana wskaźnika przed następną zmianą stopy. None w dniu zmiany, gdy świeża zmiana
    czeka na notowanie (`days` jak w `awaiting_quote`), kredyt czeka na ręczną korektę albo nie
    ma już następnej zmiany."""
    if threshold <= 0 or not lo.auto_reprice:
        return None
    last, upcoming = reset_dates(lo, today)
    if last == today or upcoming >= lo.last_payment_date:
        return None
    if awaiting_quote(conn, lo, today, days) or pending(conn, lo, today):
        return None
    quote = wibor.at(conn, lo.reference_index, today)
    if quote is None:
        return None
    diff = quote[1] - lo.reference_rate
    step = int(abs(diff) // threshold)
    if step < 1:
        return None
    effect = rate_effect(lo, upcoming, lo.reference_rate, quote[1])
    if effect is None:
        return None
    return Move(upcoming, quote[1], quote[0], diff, step, effect)


def forecast(conn: sqlite3.Connection, lo: Loan, today: date) -> Forecast | None:
    """Rata od najbliższej zmiany oprocentowania: z ostatniego notowania, a po dniu ustalenia
    stawki — z notowania z tego dnia. None: brak daty zmiany lub notowań albo kredyt czeka na
    korektę."""
    if lo.rate_reset_date is None or pending(conn, lo, today):
        return None
    reset = reset_dates(lo, today)[1]
    fixed = _fixed(conn, lo.reference_index, reset, today)
    quote = fixed or wibor.at(conn, lo.reference_index, today)
    if quote is None:
        return None
    return _after_reset(conn, lo, today, quote, reset, fixed is not None)


def _grow(
    acc: savings.Account, start: Decimal, today: date, dates: list[date], deposits: list[Decimal]
) -> Decimal:
    bal, prev = start, today
    for day, deposit in zip(dates, deposits, strict=True):
        gross = savings.daily(acc, bal, prev) * (day - prev).days
        bal += savings.net(gross) + deposit
        prev = day
    return bal


def _balance(rows: list[Installment], dates: list[date], start: Decimal) -> Decimal:
    done = [r for r in rows if r.day <= dates[-1]] if dates else []
    return done[-1].balance if done else start


def simulate(
    lo: Loan,
    scen: Scenario,
    today: date,
    acc: savings.Account,
    months: int | None = None,
) -> Result | None:
    """Wynik scenariusza na horyzoncie `months` (None = do końca kredytu); None, gdy spłacony."""
    balance, prev, seed = _start(lo, today)
    when = max(today, prev)
    no_overpay = replace(scen, lump=ZERO, monthly=ZERO)
    base = loan.run(lo, balance, prev, when, no_overpay, seed)
    if not base:
        return None
    mine = loan.run(lo, balance, prev, when, scen, seed)
    end = base[-1].day if months is None else _horizon(today, months)
    dates = [r.day for r in base if r.day <= end]
    by_day = {r.day: r for r in mine}
    zero = Installment(today, ZERO, ZERO, ZERO)
    spent = [r.payment + scen.monthly for r in base if r.day <= end]
    paid = [by_day.get(d, zero).payment + by_day.get(d, zero).extra for d in dates]
    over = [s - p for s, p in zip(spent, paid, strict=True)]
    wealth_over = _grow(acc, ZERO, when, dates, over) - _balance(mine, dates, balance - scen.lump)
    wealth_save = _grow(acc, scen.lump, when, dates, [scen.monthly] * len(dates)) - _balance(
        base, dates, balance
    )
    probe = scen.lump or Decimal(1000)
    gross = savings.daily(acc, probe, when) * 365 * 100 / probe
    return Result(
        Outcome(base),
        Outcome(mine),
        end,
        loan.trim_rate(scen.rate(lo, when, when)),
        gross,
        wealth_over.quantize(money.CENT),
        wealth_save.quantize(money.CENT),
    )


def overpay_gain(lo: Loan, lump: Decimal, today: date, months: int | None = None) -> Decimal | None:
    """Zysk z jednorazowej nadpłaty (krótszy okres; POLSTR 1M: niższa rata, bo bank nie skraca
    okresu bez aneksu) względem trzymania gotówki bez odsetek, na
    koniec horyzontu: zaoszczędzone odsetki i raty (bez oprocentowania uwolnionej gotówki).
    Na całym okresie kredytu = zaoszczędzone odsetki; None, gdy kredyt spłacony."""
    variant = "lower" if lo.reference_index == "POLSTR1M" else "shorten"
    res = simulate(lo, Scenario(lump=lump, variant=variant), today, account_for(None), months)
    if res is None:
        return None
    done = [r for r in res.base.rows if r.day <= res.horizon_end]
    base_balance = done[-1].balance if done else _start(lo, today)[0]
    return (res.wealth_overpay + base_balance - lump).quantize(money.CENT)


def variants(
    lo: Loan, scen: Scenario, today: date, step: Decimal = STEPS[0]
) -> list[tuple[Decimal, Outcome, Outcome, Outcome]]:
    """Tabela: zmiana WIBOR (−2…+2 kroki po `step`) × (bez nadpłaty, krótszy okres, niższa rata),
    ta sama nadpłata."""
    balance, prev, seed = _start(lo, today)
    when = max(today, prev)
    out = []
    for delta in (step * k for k in range(-2, 3)):
        sc = replace(scen, wibor_delta=delta)

        def run(s: Scenario) -> Outcome:
            return Outcome(loan.run(lo, balance, prev, when, s, seed))

        out.append(
            (
                delta,
                run(replace(sc, lump=ZERO, monthly=ZERO)),
                run(replace(sc, variant="shorten")),
                run(replace(sc, variant="lower")),
            )
        )
    return out
