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


def test_installments_lost_by_a_manual_edit_are_counted(conn: sqlite3.Connection) -> None:
    old = old_loan(conn)
    lo = polstr(conn, name="Nowy", compare_loan_id=str(old))
    feed(conn, {"2026-02-20": "5.00000"})
    loan_sim.reprice(conn, FEB)
    make(
        conn,
        loan_id=lo.id,
        name="Nowy",
        principal="90000",
        principal_date="2026-04-20",
        reference_index="POLSTR1M",
        rate_reset_date="2026-04-20",
    )
    history(conn, daily(date(2026, 1, 1), TODAY))
    got = run(conn, loan.get(conn, lo.id))
    assert got.missing == 2  # marzec i kwiecień: ani w śladach, ani w harmonogramie
    assert date(2026, 3, 20) not in [r.day for r in got.rows]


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
