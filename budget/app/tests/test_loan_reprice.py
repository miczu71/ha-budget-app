"""Automatyczne przeliczenie kredytu POLSTR 1M w dniu zmiany stopy (M41 E3b)."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from decimal import Decimal

import pytest

from budget import inbox, loan, loan_sim, money, summary
from budget.snapshot import Snapshot
from budget.storage import db

from .test_categorize_engine import add, conn
from .test_loan import _series, bank, make, quotes

__all__ = ["conn"]

FEB, MAR, APR = date(2026, 2, 20), date(2026, 3, 20), date(2026, 4, 20)


def polstr(c: sqlite3.Connection, **kw: object) -> loan.Loan:
    """120 000 zł, 4% + 2%, 12 rat od 20.02; pierwsza zmiana stopy 20.02."""
    args: dict[str, object] = {"principal_date": "2026-01-20", "rate_reset_date": "2026-02-20"}
    args.update(kw)
    return bank(c, **args)


def feed(c: sqlite3.Connection, by_day: dict[str, str]) -> None:
    quotes(c, by_day, "polstr1m")


def trail(c: sqlite3.Connection) -> list[str]:
    return [r[0] for r in c.execute("SELECT reset_date FROM loan_reprice ORDER BY reset_date")]


def test_reprice_matches_manual_calculation_and_keeps_a_trail(conn: sqlite3.Connection) -> None:
    lo = polstr(conn, installment="10328", first_payment_date="2026-02-20")
    before = loan.schedule(lo)
    feed(conn, {"2026-02-20": "5.00000"})
    loan_sim.reprice(conn, FEB)
    new = loan.get(conn, lo.id)
    # odsetki 120 000 × 6% × 31/365 = 611,51; kapitał 10 328 − 611,51 = 9 716,49
    assert (new.principal, new.principal_date) == (Decimal("110283.51"), FEB)
    assert (str(new.reference_rate), new.installment, new.first_payment_date) == (
        "5.00",
        None,
        None,
    )
    assert new.rate_reset_date == FEB
    rows = loan.schedule(new)
    # 11 rat przy 7%, w górę do złotówki; odsetki marcowe za 28 dni
    assert (rows[0].day, rows[0].payment, rows[0].interest) == (MAR, 10381, Decimal("592.21"))
    paid = loan.Installment(FEB, Decimal("611.51"), Decimal("9716.49"), Decimal("110283.51"))
    assert loan.history(conn, new) == [paid]
    assert [r.payment for r in loan.history(conn, new)] == [before[0].payment]
    (rec,) = loan.reprices(conn, lo.id)
    assert (rec.reset, rec.quote_day) == (FEB, FEB)
    assert (rec.old_principal, rec.old_principal_date) == (Decimal(120000), date(2026, 1, 20))
    assert (rec.old_rate, rec.old_installment) == (Decimal(4), Decimal(10328))
    assert rec.old_first_payment_date == FEB
    assert (rec.principal, rec.rate) == (Decimal("110283.51"), Decimal(5))


def test_reprice_agrees_with_the_forecast_before_it(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)
    feed(conn, {"2026-02-20": "5.00000"})
    fc = loan_sim.pending(conn, lo, FEB)
    assert fc is not None
    loan_sim.reprice(conn, FEB)
    new = loan.get(conn, lo.id)
    assert loan.schedule(new)[0].payment == fc.installment
    assert loan_sim.pending(conn, new, FEB) is None


def test_overdue_changes_go_one_by_one_and_second_run_changes_nothing(
    conn: sqlite3.Connection,
) -> None:
    lo = polstr(conn)
    feed(conn, {"2026-02-20": "5.00000", "2026-03-20": "4.50000", "2026-04-20": "4.50000"})
    loan_sim.reprice(conn, date(2026, 4, 25))
    new = loan.get(conn, lo.id)
    # kwiecień: stawka ta sama co w kredycie — bez zapisu
    assert trail(conn) == ["2026-02-20", "2026-03-20"]
    assert (new.principal, new.principal_date) == (Decimal("100494.72"), MAR)
    assert str(new.reference_rate) == "4.50" and loan.schedule(new)[0].payment == 10352
    assert [(r.day, r.payment) for r in loan.history(conn, new)] == [(FEB, 10328), (MAR, 10381)]
    changes = conn.total_changes
    loan_sim.reprice(conn, date(2026, 4, 25))
    assert conn.total_changes == changes and loan.get(conn, lo.id) == new


def test_missing_quote_stops_at_that_change(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)
    loan_sim.reprice(conn, FEB)  # bez notowań
    assert loan.get(conn, lo.id) == lo and trail(conn) == []
    # marcowego brak: kwietniowej nie przeliczamy
    feed(conn, {"2026-02-20": "5.00000", "2026-04-20": "4.50000"})
    loan_sim.reprice(conn, APR)
    assert trail(conn) == ["2026-02-20"]
    assert loan.get(conn, lo.id).principal_date == FEB


def test_manual_undo_stays(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)
    feed(conn, {"2026-02-20": "5.00000"})
    loan_sim.reprice(conn, FEB)
    make(conn, loan_id=lo.id, reference_index="POLSTR1M", principal="120000",
         principal_date="2026-01-20", last_payment_date="2027-01-20",
         rate_reset_date="2026-02-20")  # fmt: skip
    undone = loan.get(conn, lo.id)
    loan_sim.reprice(conn, date(2026, 2, 21))
    assert loan.get(conn, lo.id) == undone and trail(conn) == ["2026-02-20"]
    assert loan.history(conn, undone) == []  # rata z 20.02 jest znów w harmonogramie
    # cofnięta zmiana czeka na ręczny wpis jak dawniej
    ctx = inbox.Context(datetime(2026, 2, 21, 8), Snapshot(conn))
    (card,) = inbox.loan_reset(conn, ctx, inbox.BalanceMemo())
    assert "Wpisz nowy kapitał" in card.detail


@pytest.mark.parametrize(
    "kw",
    [
        {"last_payment_date": "2026-02-20"},  # zmiana w dniu ostatniej raty
        {"rate_reset_date": "2026-02-18"},  # w dniu zmiany nie ma raty
    ],
)
def test_no_installment_to_close_the_period_stops(
    conn: sqlite3.Connection, kw: dict[str, str]
) -> None:
    lid = polstr(conn).id
    # prosto do bazy: `loan.save` nie przyjmuje daty zmiany poza dniem raty
    for column, value in kw.items():
        conn.execute(f"UPDATE loan SET {column} = ? WHERE id = ?", (value, lid))
    lo = loan.get(conn, lid)
    feed(conn, {"2026-02-18": "5.00000", "2026-02-20": "5.00000", "2026-03-18": "5.00000"})
    loan_sim.reprice(conn, date(2026, 3, 25))
    assert loan.get(conn, lo.id) == lo and trail(conn) == []


def test_no_change_before_the_first_reset_date(conn: sqlite3.Connection) -> None:
    lo = polstr(conn, rate_reset_date="2026-03-20")
    feed(conn, {"2026-02-20": "5.00000", "2026-03-20": "5.00000"})
    assert loan_sim.due_resets(lo, date(2026, 3, 19)) == []
    assert loan_sim.due_resets(lo, date(2026, 4, 20)) == [MAR, APR]
    later = polstr(conn, name="B", principal_date="2026-03-20", rate_reset_date="2026-02-20")
    assert loan_sim.due_resets(later, date(2026, 4, 20)) == [APR]


def test_wibor_loan_is_left_alone(conn: sqlite3.Connection) -> None:
    lid = make(conn, rate_reset_date="2026-09-09")
    quotes(conn, {"2026-12-04": "5.00"})
    lo = loan.get(conn, lid)
    loan_sim.reprice(conn, date(2026, 12, 10))
    assert loan.get(conn, lid) == lo and trail(conn) == [] and loan_sim.due_resets(lo, MAR) == []


def test_month_amount_and_drift_keep_the_paid_installment(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)
    sid = _series(conn)
    loan.set_series(conn, lo.id, sid)
    feed(conn, {"2026-02-20": "5.00000"})
    loan_sim.reprice(conn, FEB)
    plan = loan.series_plans(conn)[sid]
    assert plan[date(2026, 2, 1)] == 10328 and plan[date(2026, 3, 1)] == 10381

    def cards() -> list[inbox.Item]:
        ctx = inbox.Context(datetime(2026, 2, 23, 8), Snapshot(conn))
        return inbox.loan_rate(conn, ctx, inbox.BalanceMemo())

    add(conn, "-10328.00", kind="loan", day="2026-02-20", description="rata")
    assert cards() == []
    conn.execute("UPDATE txn SET amount = '-11000.00'")
    (card,) = cards()
    assert f"{summary.zl(Decimal(10328))} w harmonogramie" in card.detail


def test_bell_and_push_say_recalculated(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)
    feed(conn, {"2026-02-20": "5.00000", "2026-03-20": "4.50000"})
    loan_sim.reprice(conn, MAR)

    def cards(day: int) -> list[inbox.Item]:
        ctx = inbox.Context(datetime(2026, 3, day, 8), Snapshot(conn))
        return inbox.loan_reset(conn, ctx, inbox.BalanceMemo())

    (card,) = cards(20)  # także w sam dzień zmiany
    assert card.kind == "loan_reset" and card.link == f"/loan#loan-{lo.id}"
    assert "nowe oprocentowanie 6,50%" in card.title
    new, old = summary.zl(Decimal(10352)), summary.zl(Decimal(10381))
    assert f"przeliczono, nowa rata {new} zamiast {old}" in card.detail
    assert "Wpisz" not in card.detail
    assert cards(23) and cards(24) == []
    (msg,) = summary.loan_reset_messages(conn, MAR)
    assert (msg.kind, msg.period) == (f"loan_reset_{lo.id}", "2026-03-20")
    assert "POLSTR 1M 4,50%" in msg.text and "oprocentowanie 6,50%" in msg.text
    assert f"Następna rata 20.04: {money.pl(Decimal(10352), 'PLN')} (−" in msg.text
    assert "zaktualizuj" not in msg.text
    assert summary.loan_reset_messages(conn, date(2026, 3, 24)) == []
    due = summary.due(Snapshot(conn), datetime(2026, 3, 20, 7))
    assert [m for m in due if "loan" in m.kind] == [msg]


def paid_card(c: sqlite3.Connection, day: str, amount: str) -> list[inbox.Item]:
    c.execute("DELETE FROM txn")
    add(c, amount, kind="loan", day=day, description="rata")
    ctx = inbox.Context(datetime(2026, 4, 25, 8), Snapshot(c))
    return inbox.loan_rate(c, ctx, inbox.BalanceMemo())


def test_month_with_unchanged_rate_between_changes_stays_in_history(
    conn: sqlite3.Connection,
) -> None:
    lo = polstr(conn)
    sid = _series(conn)
    loan.set_series(conn, lo.id, sid)
    feed(conn, {"2026-02-20": "5.00000", "2026-03-20": "5.00000", "2026-04-20": "4.50000"})
    loan_sim.reprice(conn, APR)
    assert trail(conn) == ["2026-02-20", "2026-04-20"]
    new = loan.get(conn, lo.id)
    rows = loan.history(conn, new)
    assert [(r.day, r.payment) for r in rows] == [(FEB, 10328), (MAR, 10381), (APR, 10381)]
    assert rows[-1].balance == new.principal
    assert loan.series_plans(conn)[sid][date(2026, 3, 1)] == 10381
    assert paid_card(conn, "2026-03-20", "-10381.00") == []
    (card,) = paid_card(conn, "2026-03-20", "-11000.00")
    assert f"{summary.zl(Decimal(10381))} w harmonogramie" in card.detail


def test_broken_first_installment_before_the_first_change_stays_in_history(
    conn: sqlite3.Connection,
) -> None:
    lo = polstr(conn, principal_date="2026-01-05")  # pierwsza rata 20.01 za 15 dni
    sid = _series(conn)
    loan.set_series(conn, lo.id, sid)
    before = loan.schedule(lo)
    broken = before[0].payment
    assert broken != before[1].payment
    feed(conn, {"2026-02-20": "5.00000"})
    loan_sim.reprice(conn, FEB)
    new = loan.get(conn, lo.id)
    assert [(r.day, r.payment, r.balance) for r in loan.history(conn, new)] == [
        (r.day, r.payment, r.balance) for r in before[:2]
    ]
    assert loan.series_plans(conn)[sid][date(2026, 1, 1)] == broken
    assert paid_card(conn, "2026-01-20", str(-broken)) == []
    (card,) = paid_card(conn, "2026-01-20", "-20000.00")
    assert f"{summary.zl(broken)} w harmonogramie" in card.detail
    # późniejsza zmiana warunków nie przepisuje zapłaconych rat
    kept = loan.history(conn, new)
    conn.execute("UPDATE loan SET margin = '1.00', day_count = '30E360', payment_day = 5")
    assert loan.history(conn, loan.get(conn, lo.id)) == kept


def test_after_undo_the_newer_trail_wins(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)
    feed(conn, {"2026-02-20": "5.00000"})
    loan_sim.reprice(conn, FEB)
    make(conn, loan_id=lo.id, reference_index="POLSTR1M", principal="120000",
         principal_date="2026-01-20", last_payment_date="2027-01-20",
         rate_reset_date="2026-02-20", margin="1")  # fmt: skip
    undone = loan.schedule(loan.get(conn, lo.id))
    feed(conn, {"2026-02-20": "5.00000", "2026-03-20": "4.50000"})
    loan_sim.reprice(conn, MAR)
    rows = loan.history(conn, loan.get(conn, lo.id))
    assert [(r.day, r.payment) for r in rows] == [(r.day, r.payment) for r in undone[:2]]


@pytest.mark.parametrize("january", [{}, {"2026-01-20": "5.00000"}])
def test_change_before_the_first_row_is_skipped_with_a_warning(
    conn: sqlite3.Connection, january: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    lo = polstr(
        conn,
        principal_date="2026-01-05",
        rate_reset_date="2026-01-20",
        first_payment_date="2026-02-20",
    )
    feed(conn, {**january, "2026-02-20": "5.00000"})
    assert loan_sim.reprice(conn, FEB)
    assert trail(conn) == ["2026-02-20"] and loan.get(conn, lo.id).principal_date == FEB
    assert "2026-01-20" in caplog.text


def test_missing_installment_on_the_change_day_warns(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    lid = polstr(conn).id
    conn.execute("UPDATE loan SET rate_reset_date = '2026-02-25' WHERE id = ?", (lid,))
    feed(conn, {"2026-02-25": "5.00000"})
    assert not loan_sim.reprice(conn, date(2026, 2, 26))
    assert "2026-02-25" in caplog.text and trail(conn) == []


@pytest.mark.parametrize(
    ("day", "applies"),
    [("2026-02-19", False), ("2026-02-20", True)],  # zastępstwo / notowanie z dnia fixingu
)
def test_substitute_quote_waits_while_the_reading_fails(
    conn: sqlite3.Connection, day: str, applies: bool
) -> None:
    polstr(conn)
    stored = {day: "5.00000", "2026-02-23": "5.00000"}
    broken = {"error": "WibError: układ", "error_since": "2026-02-23T07:00:00"}
    db.kv_set(conn, "polstr1m", {"quotes": stored, **broken})
    assert loan_sim.reprice(conn, date(2026, 2, 24)) is applies
    if not applies:  # po udanym odczycie to znów zwykłe święto
        db.kv_set(conn, "polstr1m", {"quotes": stored})
        assert loan_sim.reprice(conn, date(2026, 2, 24))


def test_wibor_substitute_quote_ignores_the_reading_error(conn: sqlite3.Connection) -> None:
    broken = {"error": "WibError: układ", "error_since": "2026-09-08T07:00:00"}
    db.kv_set(conn, "wibor", {"quotes": {"2026-09-03": "5.00"}, **broken})
    lo = loan.get(conn, make(conn, rate_reset_date="2026-09-09"))
    fc = loan_sim.pending(conn, lo, date(2026, 9, 10))
    assert fc is not None and fc.quote_day == date(2026, 9, 3)


def test_decreasing_loan_is_repriced(conn: sqlite3.Connection) -> None:
    lo = polstr(conn, installment_kind="decreasing")
    before = loan.schedule(lo)
    # odsetki 120 000 × 6% × 31/365; część kapitałowa 120 000 / 12
    assert (before[0].interest, before[0].principal) == (Decimal("611.51"), 10000)
    feed(conn, {"2026-02-20": "5.00000"})
    assert loan_sim.reprice(conn, FEB)
    new = loan.get(conn, lo.id)
    assert (new.principal, new.principal_date) == (Decimal("110000.00"), FEB)
    rows = loan.schedule(new)
    # 7%: 110 000 × 28/365 i 100 000 × 31/365; kapitał dalej po 10 000
    assert [(r.interest, r.principal) for r in rows[:2]] == [
        (Decimal("590.68"), 10000),
        (Decimal("594.52"), 10000),
    ]
    assert len(rows) == 11 and rows[-1].balance == 0
    assert [(r.day, r.payment) for r in loan.history(conn, new)] == [(FEB, before[0].payment)]
