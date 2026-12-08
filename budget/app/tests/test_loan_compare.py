"""Porównanie odsetek aktywnego kredytu z poprzednim (M42 E1)."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from decimal import Decimal

import pytest

from budget import loan, loan_compare, loan_sim
from budget.storage import db

from .test_categorize_engine import conn
from .test_loan import make
from .test_loan_reprice import FEB, feed, polstr

__all__ = ["conn"]

TODAY = date(2026, 6, 15)


def history(c: sqlite3.Connection, by_day: dict[date, str]) -> None:
    payload = {d.isoformat(): v for d, v in by_day.items()}
    db.kv_set(c, "rate_history_wibor3m", {"quotes": payload})


def daily(first: date, last: date, rate: str = "4") -> dict[date, str]:
    return {first + timedelta(days=n): rate for n in range((last - first).days + 1)}


def old_loan(c: sqlite3.Connection, **kw: object) -> int:
    args: dict[str, object] = {"name": "Stary", "rate_reset_date": "2026-01-20"}
    args.update(kw)
    old = make(c, **args)
    loan.archive(c, old)
    return old


def pair(c: sqlite3.Connection, **old: object) -> loan.Loan:
    """Nowy: 100 000 zł, 4% + 2%, WIBOR 3M; porównywany ze starym o parametrach `old`."""
    return loan.get(c, make(c, compare_loan_id=str(old_loan(c, **old))))


def run(c: sqlite3.Connection, lo: loan.Loan, today: date = TODAY) -> loan_compare.Comparison:
    found = loan_compare.compare(c, lo, today)
    assert found is not None
    return found


def test_without_compare_loan_there_is_nothing(conn: sqlite3.Connection) -> None:
    assert loan_compare.compare(conn, loan.get(conn, make(conn)), TODAY) is None


def test_same_terms_and_flat_quote_give_no_difference(conn: sqlite3.Connection) -> None:
    lo = pair(conn)
    history(conn, daily(date(2026, 1, 1), TODAY))
    got = run(conn, lo)
    assert got.problem is None and got.missing == 0
    assert [r.day for r in got.rows] == [i.day for i in loan.schedule(lo)]
    assert all(r.interest_new == r.interest_base for r in got.rows)
    assert all(r.total_new == r.total_base for r in got.rows)
    assert got.saved_to_date == got.saved_total == 0
    assert got.rows[-1].total_new == sum(i.interest for i in loan.schedule(lo))


def test_next_reset_takes_the_quote_of_the_fixing_day(conn: sqlite3.Connection) -> None:
    lo = pair(conn)
    quoted = daily(date(2026, 1, 1), date(2027, 1, 31))
    quoted[date(2026, 4, 15)] = "5"  # fixing zmiany z 20.04
    quoted.update(daily(date(2026, 4, 16), date(2026, 4, 20), "6"))
    history(conn, quoted)
    got = run(conn, lo, date(2027, 2, 1))
    rows = {r.day: r for r in got.rows}
    for day in (date(2026, 2, 20), date(2026, 3, 20)):
        assert rows[day].interest_base == rows[day].interest_new
    balance = {i.day: i.balance for i in loan.schedule(lo)}[date(2026, 3, 20)]
    expected = (balance * 7 / 100 / 12).quantize(Decimal("0.01"))
    assert rows[date(2026, 4, 20)].interest_base == expected
    assert rows[date(2026, 6, 20)].interest_base > rows[date(2026, 6, 20)].interest_new


def test_future_rows_are_forecast_with_the_last_known_quote(conn: sqlite3.Connection) -> None:
    today = date(2026, 5, 1)
    lo = pair(conn, margin="3")
    quoted = daily(date(2026, 1, 1), today)
    quoted[today] = "5"
    history(conn, quoted)
    got = run(conn, lo, today)
    assert [r.forecast for r in got.rows] == [r.day > today for r in got.rows]
    past = [r for r in got.rows if not r.forecast]
    assert len(past) == 3
    assert got.saved_to_date == sum(r.interest_base - r.interest_new for r in past) > 0
    assert got.saved_total == got.rows[-1].total_base - got.rows[-1].total_new
    assert got.saved_total > got.saved_to_date
    # od zmiany 20.07 (fixing w przyszłości) ostatnie znane notowanie: 5% + 3%
    balance = {r.day: r for r in got.rows}
    base = loan.schedule(loan.get(conn, make(conn, name="Wzór", margin="3")))
    assert balance[date(2026, 6, 20)].interest_base == base[4].interest
    july = (base[4].balance * 8 / 100 / 12).quantize(Decimal("0.01"))
    assert balance[date(2026, 7, 20)].interest_base == july


def test_missing_quote_of_a_past_reset_is_a_problem(conn: sqlite3.Connection) -> None:
    lo = pair(conn)
    history(conn, daily(date(2026, 1, 1), date(2026, 1, 31)))
    got = run(conn, lo)
    assert got.rows == [] and got.saved_total == got.saved_to_date == 0
    assert got.problem is not None
    assert "WIBOR 3M" in got.problem and "15.04.2026" in got.problem


def test_reset_before_the_start_falls_back_to_the_rate_of_the_old_loan(
    conn: sqlite3.Connection,
) -> None:
    """Zmiana obowiązująca w dniu startu bywa sprzed dziennego zbierania notowań."""
    lo = pair(conn)
    history(conn, daily(date(2026, 4, 1), TODAY))
    got = run(conn, lo)
    assert got.problem is None and got.saved_total == 0


def test_no_quotes_at_all_is_a_problem(conn: sqlite3.Connection) -> None:
    got = run(conn, pair(conn))
    assert got.rows == [] and got.problem is not None


def test_old_loan_without_reset_date_is_a_problem(conn: sqlite3.Connection) -> None:
    lo = pair(conn, rate_reset_date=None)
    history(conn, daily(date(2026, 1, 1), TODAY))
    got = run(conn, lo)
    assert got.rows == [] and got.problem is not None
    assert "daty zmiany" in got.problem


def test_start_comes_from_the_first_reprice_trail(conn: sqlite3.Connection) -> None:
    old = old_loan(conn)
    lo = polstr(conn, name="Nowy", compare_loan_id=str(old), first_payment_date="2026-02-20")
    feed(conn, {"2026-02-20": "5.00000", "2026-03-20": "4.50000", "2026-04-20": "4.50000"})
    loan_sim.reprice(conn, date(2026, 4, 25))
    history(conn, daily(date(2026, 1, 1), TODAY))
    got = run(conn, loan.get(conn, lo.id))
    first = got.rows[0]
    assert (first.day, first.interest_new) == (FEB, Decimal("611.51"))
    assert first.interest_base == Decimal("600.00")  # 120 000 × 6% / 12
    assert got.missing == 0 and len(got.rows) == 12


def test_late_first_installment_survives_the_reprice(conn: sqlite3.Connection) -> None:
    old = old_loan(conn)
    lo = polstr(conn, name="Nowy", compare_loan_id=str(old), first_payment_date="2026-03-20")
    feed(conn, {"2026-02-20": "4.00000", "2026-03-20": "5.00000"})
    loan_sim.reprice(conn, date(2026, 3, 25))
    history(conn, daily(date(2026, 1, 1), TODAY))
    new = loan.get(conn, lo.id)
    assert new.first_payment_date is None
    got = run(conn, new)
    assert got.rows[0].day == date(2026, 3, 20) and got.missing == 0


def move_payment_day_after_reprice(
    c: sqlite3.Connection, loan_id: int, index: int, **kw: object
) -> None:
    """Przeliczenie po racie `index`, potem zmiana dnia raty z 20 na 25: starsze raty bazy nie
    mają pary w faktycznych."""
    lo = loan.get(c, loan_id)
    paid = loan.schedule(lo)[index]
    loan.record_reprice(c, lo, paid, paid.day, lo.reference_rate)
    make(
        c,
        loan_id=loan_id,
        name=lo.name,
        principal=str(paid.balance),
        principal_date=paid.day.isoformat(),
        payment_day="25",
        **kw,
    )


def test_holes_before_the_last_actual_installment_are_counted(
    conn: sqlite3.Connection,
) -> None:
    lo = pair(conn)
    move_payment_day_after_reprice(conn, lo.id, 1)
    history(conn, daily(date(2026, 1, 1), TODAY))
    got = run(conn, loan.get(conn, lo.id))
    assert got.problem is None and got.missing == 2  # 25.01 i 25.02
    assert got.rows[0].day == date(2026, 3, 25)
    assert got.saved_total == got.rows[-1].total_base - got.rows[-1].total_new


MANUAL = "Kapitał kredytu zmieniono ręcznie"


def start_of(lo: loan.Loan) -> tuple[Decimal | None, date | None, date | None]:
    return (lo.compare_principal, lo.compare_principal_date, lo.compare_first_payment_date)


def test_start_is_stored_on_enable_kept_and_cleared(conn: sqlite3.Connection) -> None:
    old = old_loan(conn)
    other = old_loan(conn, name="Inny stary")
    new = make(conn, compare_loan_id=str(old), first_payment_date="2026-02-20")
    first = (Decimal(100000), date(2026, 1, 21), date(2026, 2, 20))
    assert start_of(loan.get(conn, new)) == first
    changed = {"principal": "90000", "principal_date": "2026-03-20"}
    make(conn, loan_id=new, compare_loan_id=str(old), **changed)
    assert start_of(loan.get(conn, new)) == first
    make(conn, loan_id=new, **changed)  # brak pola
    assert start_of(loan.get(conn, new)) == first
    make(conn, loan_id=new, compare_loan_id=str(other), **changed)
    assert start_of(loan.get(conn, new)) == (Decimal(90000), date(2026, 3, 20), None)
    make(conn, loan_id=new, compare_loan_id="", **changed)
    assert start_of(loan.get(conn, new)) == (None, None, None)


def test_enabling_after_a_reprice_starts_from_the_first_trail(conn: sqlite3.Connection) -> None:
    old = old_loan(conn)
    lo = polstr(conn, name="Nowy", first_payment_date="2026-02-20")
    feed(conn, {"2026-02-20": "5.00000"})
    loan_sim.reprice(conn, FEB)
    now = loan.get(conn, lo.id)
    make(
        conn,
        loan_id=lo.id,
        name="Nowy",
        principal=str(now.principal),
        principal_date="2026-02-20",
        reference_rate="5",
        reference_index="POLSTR1M",
        rate_reset_date="2026-02-20",
        last_payment_date=now.last_payment_date.isoformat(),
        compare_loan_id=str(old),
    )
    assert start_of(loan.get(conn, lo.id)) == (Decimal(120000), date(2026, 1, 20), FEB)
    history(conn, daily(date(2026, 1, 1), TODAY))
    got = run(conn, loan.get(conn, lo.id))
    assert got.problem is None and got.rows[0].day == FEB
    assert (got.start_principal, got.start_date) == (Decimal(120000), date(2026, 1, 20))


@pytest.mark.parametrize(
    "edit", [{"principal": "80000"}, {"principal_date": "2026-03-20"}], ids=["kwota", "data"]
)
def test_manual_correction_of_capital_is_a_problem(
    conn: sqlite3.Connection, edit: dict[str, str]
) -> None:
    lo = pair(conn)
    make(conn, loan_id=lo.id, **edit)
    history(conn, daily(date(2026, 1, 1), TODAY))
    got = run(conn, loan.get(conn, lo.id))
    assert got.problem is not None and MANUAL in got.problem
    assert got.rows == [] and got.saved_to_date == got.saved_total == 0


def reprice_then_edit(c: sqlite3.Connection, **edit: str) -> loan_compare.Comparison:
    """Kredyt POLSTR 1M z porównaniem, jedno przeliczenie 20.02, potem ręczny zapis."""
    lo = polstr(c, name="Nowy", compare_loan_id=str(old_loan(c)))
    feed(c, {"2026-02-20": "5.00000"})
    loan_sim.reprice(c, FEB)
    make(
        c,
        loan_id=lo.id,
        name="Nowy",
        reference_index="POLSTR1M",
        rate_reset_date="2026-02-20",
        last_payment_date=lo.last_payment_date.isoformat(),
        **edit,
    )
    history(c, daily(date(2026, 1, 1), TODAY))
    return run(c, loan.get(c, lo.id))


def test_manual_correction_after_a_reprice_is_a_problem(conn: sqlite3.Connection) -> None:
    got = reprice_then_edit(conn, principal="90000", principal_date="2026-04-20")
    assert got.problem is not None and MANUAL in got.problem


def test_manual_undo_of_a_reprice_is_allowed(conn: sqlite3.Connection) -> None:
    got = reprice_then_edit(conn, principal="120000.00", principal_date="2026-01-20")
    assert got.problem is None and got.rows


def test_fixing_days_start_from_the_stored_start(conn: sqlite3.Connection) -> None:
    lo = pair(conn)
    make(conn, loan_id=lo.id, principal="90000", principal_date="2026-05-20")
    got = loan_compare.fixing_days(conn, [loan.get(conn, lo.id)], TODAY)
    assert got == {"WIBOR3M": [date(2026, 4, 15)]}


def test_installments_after_one_side_is_repaid_count_with_zero(
    conn: sqlite3.Connection,
) -> None:
    old = old_loan(conn)
    new = make(conn, compare_loan_id=str(old), installment="20000")
    history(conn, daily(date(2026, 1, 1), TODAY))
    lo = loan.get(conn, new)
    paid = loan.schedule(lo)
    base = loan.schedule(loan.get(conn, make(conn, name="Wzór")))
    got = run(conn, lo)
    assert len(paid) < len(base) == len(got.rows)
    assert got.missing == 0
    assert all(r.interest_new == 0 for r in got.rows[len(paid) :])
    assert got.saved_total == sum(i.interest for i in base) - sum(i.interest for i in paid)
    late = run(conn, lo, date(2027, 2, 1))  # już po spłacie: to nie są dziury
    assert late.missing == 0 and late.saved_to_date == late.saved_total


def test_fallback_rate_of_the_old_loan_is_used_and_flagged(conn: sqlite3.Connection) -> None:
    lo = pair(conn, reference_rate="5")  # stary 5% + 2%, nowy 4% + 2%
    history(conn, daily(date(2026, 4, 1), TODAY))
    got = run(conn, lo)
    assert got.fallback_rate
    assert got.rows[0].interest_new == Decimal("483.33")  # 29 dni 30/360 po 6%
    assert got.rows[0].interest_base == Decimal("563.89")  # te same dni po 7%
    history(conn, daily(date(2026, 1, 1), TODAY))
    assert not run(conn, lo).fallback_rate


def test_forecast_names_the_last_quote(conn: sqlite3.Connection) -> None:
    lo = pair(conn)
    history(conn, daily(date(2026, 1, 1), date(2026, 6, 12)))
    got = run(conn, lo)
    assert (got.quote_label, got.quote_day) == ("WIBOR 3M", date(2026, 6, 12))


def test_polstr_reset_waiting_for_reprice_makes_the_amount_preliminary(
    conn: sqlite3.Connection,
) -> None:
    lo = polstr(conn, name="Nowy", compare_loan_id=str(old_loan(conn)))
    history(conn, daily(date(2026, 1, 1), TODAY))
    assert not run(conn, lo, FEB).provisional  # rata z dnia zmiany jest jeszcze po starej stopie
    assert run(conn, lo, date(2026, 3, 25)).provisional
    feed(conn, {"2026-02-20": "4.00000", "2026-03-20": "4.00000"})  # stawka bez zmian
    assert not run(conn, lo, date(2026, 3, 25)).provisional


def test_wibor_reset_not_entered_makes_the_amount_preliminary(conn: sqlite3.Connection) -> None:
    new = make(conn, rate_reset_date="2026-01-20", compare_loan_id=str(old_loan(conn)))
    history(conn, daily(date(2026, 1, 1), TODAY))
    db.kv_set(conn, "wibor", {"quotes": {"2026-04-15": "5"}})
    lo = loan.get(conn, new)
    assert not run(conn, lo, date(2026, 4, 19)).provisional
    assert run(conn, lo).provisional


@pytest.mark.parametrize("bad", ["\u00b2", "1" * 20, "-1"], ids=["indeks", "20cyfr", "minus"])
def test_compare_loan_id_garbage_is_a_loan_error(conn: sqlite3.Connection, bad: str) -> None:
    with pytest.raises(loan.LoanError):
        make(conn, compare_loan_id=bad)


def test_compare_loan_must_be_archived(conn: sqlite3.Connection) -> None:
    active = make(conn, name="Czynny")
    with pytest.raises(loan.LoanError):
        make(conn, compare_loan_id=str(active))


def test_compare_loan_is_saved_kept_and_cleared(conn: sqlite3.Connection) -> None:
    old = old_loan(conn)
    new = make(conn, compare_loan_id=str(old))
    assert loan.get(conn, new).compare_loan_id == old
    make(conn, loan_id=new)  # brak pola: bez zmiany
    assert loan.get(conn, new).compare_loan_id == old
    make(conn, loan_id=new, compare_loan_id="")
    assert loan.get(conn, new).compare_loan_id is None
    assert [lo.id for lo in loan.archived_loans(conn)] == [old]


@pytest.mark.parametrize("bad", ["self", "999", "abc"])
def test_compare_loan_must_exist_and_differ(conn: sqlite3.Connection, bad: str) -> None:
    new = make(conn)
    with pytest.raises(loan.LoanError):
        make(conn, loan_id=new, compare_loan_id=str(new) if bad == "self" else bad)
    assert loan.get(conn, new).compare_loan_id is None


def test_past_fixing_days_of_the_old_loan_are_wanted(conn: sqlite3.Connection) -> None:
    lo = pair(conn)  # start 20.01, zmiany co 3 mies.: 20.04 i 20.07
    assert loan_compare.fixing_days(conn, [lo], TODAY) == {"WIBOR3M": [date(2026, 4, 15)]}
    assert loan_compare.fixing_days(conn, [loan.get(conn, make(conn, name="Sam"))], TODAY) == {}


def test_quote_fetched_for_the_comparison_is_used(conn: sqlite3.Connection) -> None:
    lo = pair(conn)
    history(conn, daily(date(2026, 1, 1), date(2026, 3, 31)))  # przerwa wokół fixingu
    assert run(conn, lo).problem
    db.kv_set(conn, "wibor", {"quotes": {"2026-04-15": "5"}})
    assert run(conn, lo).problem is None


def test_switching_off_and_on_restarts_from_the_corrected_capital(
    conn: sqlite3.Connection,
) -> None:
    got = reprice_then_edit(conn, principal="90000", principal_date="2026-04-20")
    assert got.problem is not None and "włącz ponownie" in got.problem
    new = next(lo for lo in loan.all_loans(conn) if lo.name == "Nowy")
    for choice in ("", str(new.compare_loan_id)):
        make(
            conn,
            loan_id=new.id,
            name="Nowy",
            principal="90000",
            principal_date="2026-04-20",
            reference_index="POLSTR1M",
            rate_reset_date="2026-02-20",
            last_payment_date=new.last_payment_date.isoformat(),
            compare_loan_id=choice,
        )
    again = run(conn, loan.get(conn, new.id))
    assert again.problem is None and again.rows and again.missing == 0
    assert (again.start_principal, again.start_date) == (Decimal(90000), date(2026, 4, 20))


def test_first_installment_date_edited_before_any_reprice_moves_both_sides(
    conn: sqlite3.Connection,
) -> None:
    lo = pair(conn)
    history(conn, daily(date(2026, 1, 1), TODAY))
    make(conn, loan_id=lo.id, first_payment_date="2026-03-20")
    got = run(conn, loan.get(conn, lo.id))
    assert got.rows[0].day == date(2026, 3, 20)
    assert got.missing == 0 and got.saved_total == 0  # te same stopy i okresy


def test_reset_before_the_first_installment_is_not_preliminary(conn: sqlite3.Connection) -> None:
    lo = polstr(
        conn, name="Nowy", first_payment_date="2026-03-20", compare_loan_id=str(old_loan(conn))
    )
    history(conn, daily(date(2026, 1, 1), TODAY))
    feed(conn, {"2026-02-20": "5.00000"})  # `reprice` tę zmianę pomija
    assert not run(conn, lo, date(2026, 3, 25)).provisional


def test_wibor_reset_without_a_quote_is_preliminary(conn: sqlite3.Connection) -> None:
    new = make(conn, rate_reset_date="2026-01-20", compare_loan_id=str(old_loan(conn)))
    history(conn, daily(date(2026, 1, 1), TODAY))
    assert run(conn, loan.get(conn, new)).provisional
