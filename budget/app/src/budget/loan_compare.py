"""Porównanie odsetek kredytu z poprzednim (M42 E1).

Pytanie: ile odsetek kosztowałby ten sam kapitał z tymi samymi dniami rat po stopie i konwencji
starego kredytu. Stopa bazy to notowanie z dnia fixingu każdej zmiany oprocentowania starego
kredytu + jego marża; dla zmian, których fixing dopiero będzie — ostatnie znane notowanie. Dla
zmiany obowiązującej już w dniu startu bez zapisanego notowania — stawka wpisana w starym kredycie.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal

from budget import loan, loan_sim, money, rate_history, wibor

ZERO = money.ZERO
MANUAL_CHANGE = (
    "Kapitał kredytu zmieniono ręcznie (np. po nadpłacie), więc porównanie zawyżałoby"
    " albo gubiło różnicę."
)


@dataclass(frozen=True)
class Row:
    day: date
    interest_new: Decimal
    interest_base: Decimal
    total_new: Decimal  # narastająco
    total_base: Decimal
    forecast: bool  # rata dopiero przed nami


@dataclass(frozen=True)
class Comparison:
    rows: list[Row] = field(default_factory=list)
    saved_to_date: Decimal = ZERO  # odsetki bazy − faktyczne, raty do dziś
    saved_total: Decimal = ZERO  # to samo do końca kredytu
    problem: str | None = None  # dlaczego nie da się policzyć
    missing: int = 0  # dziury: raty bazy do dziś bez raty faktycznej, przed ostatnią faktyczną
    old_name: str = ""
    start_principal: Decimal = ZERO  # od czego liczy porównanie
    start_date: date | None = None
    fallback_rate: bool = False  # brak notowania na starcie: stawka wpisana w starym kredycie
    provisional: bool = False  # raty do dziś czekają na przeliczenie oprocentowania
    quote_day: date | None = None  # ostatnie użyte notowanie
    quote_label: str = ""


class _NoQuote(Exception):
    pass


@dataclass(frozen=True, kw_only=True)
class _OldRate(loan.Scenario):
    """Stopa starego kredytu zmienna w czasie; `now` to prawdziwe dziś (`today` z `loan.run`
    jest dniem startu przebiegu)."""

    old: loan.Loan
    anchor: date
    quotes: dict[date, Decimal]
    now: date
    since: date  # start porównywanego kredytu
    used: set[date] = field(default_factory=set)  # dni użytych notowań
    fallbacks: set[date] = field(default_factory=set)  # zmiany policzone stawką starego kredytu

    def rate(self, lo: loan.Loan, day: date, today: date) -> Decimal:
        reset = loan.resets(self.anchor, day, self.old.reset_months)[0]
        fixing = wibor.fixing_day(reset, self.old.reference_index)
        future = fixing > self.now
        quoted = max((d for d in self.quotes if future or d <= fixing), default=None)
        if quoted is None or (not future and (fixing - quoted).days > wibor.LOOKBACK):
            if reset <= self.since:
                self.fallbacks.add(reset)
                return self.old.rate
            raise _NoQuote(
                f"Brak notowania {loan.INDEXES[self.old.reference_index]} z {fixing:%d.%m.%Y}"
                f" (zmiana oprocentowania {reset:%d.%m.%Y})."
            )
        self.used.add(quoted)
        return self.quotes[quoted] + self.old.margin


def _chain_holds(conn: sqlite3.Connection, lo: loan.Loan) -> bool:
    """Czy kapitał kredytu wynika z punktu startu i samych przeliczeń. Dozwolony jest każdy stan
    z tego łańcucha, więc ręczne cofnięcie przeliczenia też."""
    allowed = {(lo.compare_principal, lo.compare_principal_date)}
    for r in loan.reprices(conn, lo.id):
        if (r.old_principal, r.old_principal_date) not in allowed:
            return False
        allowed.add((r.principal, r.reset))
    return (lo.principal, lo.principal_date) in allowed


def fixing_days(
    conn: sqlite3.Connection, loans: list[loan.Loan], today: date
) -> dict[str, list[date]]:
    """Wskaźnik → minione dni fixingu potrzebne do porównań. Stary kredyt jest zarchiwizowany,
    więc bez tego notowanie z dnia, w którym add-on nie działał, nie wróciłoby nigdy."""
    out: dict[str, list[date]] = {}
    for lo in loans:
        if lo.compare_loan_id is None:
            continue
        old = loan.get(conn, lo.compare_loan_id)
        if old.rate_reset_date is None:
            continue
        reset = lo.compare_principal_date
        assert reset is not None  # `loan.save` ustawia go razem z `compare_loan_id`
        while True:
            reset = loan.resets(old.rate_reset_date, reset, old.reset_months)[1]
            fixing = wibor.fixing_day(reset, old.reference_index)
            if fixing > today:
                break
            out.setdefault(old.reference_index, []).append(fixing)
    return out


def compare(conn: sqlite3.Connection, lo: loan.Loan, today: date) -> Comparison | None:
    """None, gdy kredyt nie ma wskazanego kredytu do porównania."""
    if lo.compare_loan_id is None:
        return None
    old = loan.get(conn, lo.compare_loan_id)
    if old.rate_reset_date is None:
        return Comparison(
            problem=f"Kredyt „{old.name}” nie ma daty zmiany oprocentowania — uzupełnij ją.",
            old_name=old.name,
        )
    if not _chain_holds(conn, lo):
        return Comparison(problem=MANUAL_CHANGE, old_name=old.name)
    start, since = lo.compare_principal, lo.compare_principal_date
    assert start is not None and since is not None
    base = replace(
        lo,
        principal=start,
        principal_date=since,
        first_payment_date=lo.compare_first_payment_date,
        reference_index=old.reference_index,
        margin=old.margin,
        day_count=old.day_count,
        round_installment=old.round_installment,
        installment=None,
        rate_reset_date=None,
    )
    scen = _OldRate(
        old=old,
        anchor=old.rate_reset_date,
        quotes=rate_history.quotes(conn, old.reference_index)
        | wibor.quotes(conn, old.reference_index),
        now=today,
        since=since,
    )
    try:
        basis = {i.day: i for i in loan.run(base, start, since, since, scen)}
    except _NoQuote as exc:
        return Comparison(problem=str(exc), old_name=old.name)
    actual = {i.day: i for i in loan.history(conn, lo) + loan.schedule(lo)}
    last_actual, last_base = max(actual, default=date.min), max(basis, default=date.min)
    rows: list[Row] = []
    total_new = total_base = saved_to_date = ZERO
    missing = 0
    for day in sorted(actual.keys() | basis.keys()):
        paid, planned = actual.get(day), basis.get(day)
        # bez pary przed końcem tej strony to dziura; po końcu — spłacone, odsetki 0
        if paid is None and day < last_actual:
            missing += day <= today
            continue
        if planned is None and day < last_base:
            continue
        interest_new = paid.interest if paid else ZERO
        interest_base = planned.interest if planned else ZERO
        total_new += interest_new
        total_base += interest_base
        if day <= today:
            saved_to_date += interest_base - interest_new
        rows.append(Row(day, interest_new, interest_base, total_new, total_base, day > today))
    return Comparison(
        rows,
        saved_to_date,
        total_base - total_new,
        missing=missing,
        old_name=old.name,
        start_principal=start,
        start_date=since,
        fallback_rate=bool(scen.fallbacks),
        provisional=loan_sim.unapplied_reset(conn, lo, today),
        quote_day=max(scen.used, default=None),
        quote_label=loan.INDEXES[old.reference_index],
    )
