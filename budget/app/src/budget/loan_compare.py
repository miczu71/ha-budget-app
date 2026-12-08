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

from budget import loan, money, rate_history, wibor

ZERO = money.ZERO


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
    missing: int = 0  # raty bazy do dziś bez raty faktycznej
    old_name: str = ""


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

    def rate(self, lo: loan.Loan, day: date, today: date) -> Decimal:
        reset = loan.resets(self.anchor, day, self.old.reset_months)[0]
        fixing = wibor.fixing_day(reset, self.old.reference_index)
        future = fixing > self.now
        quoted = max((d for d in self.quotes if future or d <= fixing), default=None)
        if quoted is None or (not future and (fixing - quoted).days > wibor.LOOKBACK):
            if reset <= self.since:
                return self.old.rate
            raise _NoQuote(
                f"Brak notowania {loan.INDEXES[self.old.reference_index]} z {fixing:%d.%m.%Y}"
                f" (zmiana oprocentowania {reset:%d.%m.%Y})."
            )
        return self.quotes[quoted] + self.old.margin


def _origin(conn: sqlite3.Connection, lo: loan.Loan) -> tuple[Decimal, date, date | None]:
    """Kapitał, data i pierwsza rata z początku kredytu: przeliczenia je przesuwają, więc po
    pierwszym przeliczeniu są w jego śladzie."""
    trail = loan.reprices(conn, lo.id)
    if trail:
        return trail[0].old_principal, trail[0].old_principal_date, trail[0].old_first_payment_date
    return lo.principal, lo.principal_date, lo.first_payment_date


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
        reset = _origin(conn, lo)[1]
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
    start, since, first = _origin(conn, lo)
    base = replace(
        lo,
        principal=start,
        principal_date=since,
        first_payment_date=first,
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
        basis = loan.run(base, start, since, since, scen)
    except _NoQuote as exc:
        return Comparison(problem=str(exc), old_name=old.name)
    actual = {i.day: i for i in loan.history(conn, lo) + loan.schedule(lo)}
    rows: list[Row] = []
    total_new = total_base = saved_to_date = ZERO
    missing = 0
    for i in basis:
        paid = actual.get(i.day)
        if paid is None:
            missing += i.day <= today
            continue
        total_new += paid.interest
        total_base += i.interest
        if i.day <= today:
            saved_to_date += i.interest - paid.interest
        rows.append(Row(i.day, paid.interest, i.interest, total_new, total_base, i.day > today))
    return Comparison(
        rows, saved_to_date, total_base - total_new, missing=missing, old_name=old.name
    )
