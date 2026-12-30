"""Kredyt hipoteczny: harmonogram i zapis (M9 E1)."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

import pytest

from budget import ha_publisher, inbox, loan, loan_sim, summary
from budget.categorize.rules import Conditions
from budget.recurring import series as S
from budget.snapshot import Snapshot
from budget.storage import db

from .test_categorize_engine import add, conn

__all__ = ["conn"]


def make(c: sqlite3.Connection, **kw: object) -> int:
    args: dict[str, object] = {
        "loan_id": None,
        "name": "Dom",
        "principal": "100000",
        "principal_date": "2026-01-21",
        "reference_rate": "4",
        "margin": "2",
        "installment_kind": "equal",
        "last_payment_date": "2027-01-20",
        "payment_day": "20",
    }
    args.update(kw)
    return loan.save(c, **args)  # type: ignore[arg-type]


def test_payment_dates_clamp_day_and_exclude_start() -> None:
    days = loan.payment_dates(date(2026, 1, 31), date(2026, 4, 30), 31)
    assert days == [date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)]
    assert loan.payment_dates(date(2026, 1, 20), date(2026, 3, 28), 20) == [
        date(2026, 2, 20),
        date(2026, 3, 28),  # ostatnia rata w dniu końca kredytu, nie w dniu raty
    ]


def test_interest_is_30_360_and_last_period_is_prorated(conn: sqlite3.Connection) -> None:
    lo = loan.get(
        conn,
        make(
            conn,
            principal="100000",
            principal_date="2026-01-20",
            reference_rate="4",
            margin="2",
            last_payment_date="2026-04-04",
        ),
    )
    rows = loan.schedule(lo)
    # pełny miesiąc: saldo × 6% / 12, niezależnie od liczby dni w miesiącu
    assert rows[0].interest == Decimal("500.00")
    assert rows[1].interest == (rows[0].balance * Decimal("0.005")).quantize(Decimal("0.01"))
    # ostatni okres 20.03 → 4.04 = 14 dni / 360
    assert rows[-1].day == date(2026, 4, 4)
    assert rows[-1].interest == (rows[-2].balance * Decimal("0.06") * 14 / 360).quantize(
        Decimal("0.01")
    )
    assert rows[-1].balance == Decimal("0.00")


def test_bank_installment_is_the_level_and_last_installment_closes(
    conn: sqlite3.Connection,
) -> None:
    lo = loan.get(conn, make(conn, installment="8600.00"))
    assert lo.installment == Decimal("8600.00")
    rows = loan.schedule(lo)
    assert {r.payment for r in rows[:-1]} == {Decimal("8600.00")}
    assert rows[-1].balance == Decimal("0.00")
    with pytest.raises(loan.LoanError):
        make(conn, name="Inny", installment="-5")
    assert loan.get(conn, make(conn, name="Trzeci", installment="  ")).installment is None


def test_equal_schedule_matches_annuity_and_closes_balance(conn: sqlite3.Connection) -> None:
    lo = loan.get(conn, make(conn))
    rows = loan.schedule(lo)
    assert (
        len(rows) == 12 and rows[0].day == date(2026, 2, 20) and rows[-1].day == date(2027, 1, 20)
    )
    assert rows[-1].balance == Decimal("0.00")
    assert sum(r.principal for r in rows) == Decimal("100000.00")
    # 100 000 zł, 6% rocznie, 12 rat: wzór annuitetowy daje 8606,64 zł
    assert rows[0].payment == pytest.approx(Decimal("8606.64"), abs=Decimal("30"))
    assert loan.summary(lo, rows, date(2026, 1, 21)).installment == rows[0].payment


def test_decreasing_has_constant_principal_and_lower_payments_later(
    conn: sqlite3.Connection,
) -> None:
    lo = loan.get(conn, make(conn, installment_kind="decreasing"))
    rows = loan.schedule(lo)
    assert {r.principal for r in rows[:-1]} == {Decimal("8333.33")}
    assert rows[-1].balance == Decimal("0.00")
    assert rows[0].payment > rows[-2].payment  # odsetki zależą od liczby dni, więc nie co miesiąc


def test_zero_rate_splits_evenly(conn: sqlite3.Connection) -> None:
    lo = loan.get(conn, make(conn, reference_rate="0", margin="0", principal="1200"))
    rows = loan.schedule(lo)
    assert all(r.interest == 0 for r in rows) and rows[0].principal == Decimal("100.00")


def test_save_validates_and_updates(conn: sqlite3.Connection) -> None:
    with pytest.raises(loan.LoanError, match="kapitał"):
        make(conn, principal="0")
    with pytest.raises(loan.LoanError, match="ostatniej raty"):
        make(conn, last_payment_date="2026-01-01")
    with pytest.raises(loan.LoanError, match="dzień raty"):
        make(conn, payment_day="40")
    with pytest.raises(loan.LoanError, match="marżę"):
        make(conn, margin="x")
    lid = make(conn)
    with pytest.raises(loan.LoanError, match="już jest"):
        make(conn, name="Dom")
    make(conn, loan_id=lid, margin="1,7", reference_rate="-0,5")
    lo = loan.get(conn, lid)
    assert lo.rate == Decimal("1.20") and len(loan.all_loans(conn)) == 1
    loan.archive(conn, lid)
    assert loan.all_loans(conn) == []


def test_summary_is_as_of_today(conn: sqlite3.Connection) -> None:
    lo = loan.get(conn, make(conn))
    rows = loan.schedule(lo)
    before = loan.summary(lo, rows, date(2026, 1, 21))
    assert before.principal == Decimal("100000.00") and before.count == 12
    mid = loan.summary(lo, rows, date(2026, 3, 25))  # po ratach 20.02 i 20.03
    assert mid.principal == rows[1].balance and mid.count == 10
    assert mid.installment == rows[2].payment and mid.payoff == date(2027, 1, 20)
    done = loan.summary(lo, rows, date(2027, 2, 1))
    assert done.principal == Decimal("0.00") and done.count == 0 and done.installment == 0


def test_drift_flags_changed_installment_only() -> None:
    lo = loan.Loan(
        1,
        "Dom",
        Decimal(100000),
        date(2026, 1, 21),
        Decimal(4),
        Decimal(2),
        "equal",
        date(2027, 1, 20),
        20,
    )
    rows = loan.schedule(lo)
    exp = rows[0].payment
    assert loan.drift(rows, date(2026, 2, 21), exp) is None
    assert loan.drift(rows, date(2026, 2, 21), exp + Decimal("0.50")) is None  # < 1%
    d = loan.drift(rows, date(2026, 2, 21), exp * Decimal("1.1"))
    assert d is not None and d.expected == exp
    assert loan.drift(rows, date(2026, 6, 5), exp * 2) is None  # daleko od dnia raty
    assert loan.drift([], date(2026, 2, 21), exp) is None


def _series(conn: sqlite3.Connection, direction: str = "out") -> int:
    return S.insert(
        conn,
        name="Rata",
        direction=direction,
        cadence="M",
        conditions=Conditions(),
        expected=Decimal("100"),
        tolerance=Decimal("10"),
        anchor_day=20,
        status="active",
        origin="manual",
        key=None,
    )


def test_set_series_rejects_income_and_unlinks(conn: sqlite3.Connection) -> None:
    lid = make(conn)
    with pytest.raises(loan.LoanError, match="wydatkowa"):
        loan.set_series(conn, lid, _series(conn, "in"))
    sid = _series(conn)
    loan.set_series(conn, lid, sid)
    assert loan.get(conn, lid).series_id == sid
    make(conn, loan_id=lid, margin="1")  # zapis parametrów nie odpina serii
    assert loan.get(conn, lid).series_id == sid
    loan.set_series(conn, lid, None)
    assert loan.get(conn, lid).series_id is None


def test_inbox_card_and_entity(conn: sqlite3.Connection) -> None:
    lid = make(conn)
    rows = loan.schedule(loan.get(conn, lid))
    loan.set_series(conn, lid, _series(conn))
    now = datetime(2026, 3, 1, 9, 0)

    def cards() -> list[inbox.Item]:
        items = inbox.items(Snapshot(conn), now, inbox.BalanceMemo())
        return [i for i in items if i.kind == "loan_rate"]

    add(conn, str(-rows[0].payment), kind="loan", day="2026-02-20", description="rata")
    assert cards() == []
    add(conn, str(-rows[1].payment * 2), kind="loan", day="2026-03-20", description="rata")
    (card,) = cards()
    assert card.link == f"/loan?edit={lid}#edit-loan" and "harmonogramie" in card.detail
    (ent,) = ha_publisher.loan_entities(conn, date(2026, 3, 25))
    assert ent.key == "loan_principal" and ent.state == str(rows[1].balance)
    assert ent.attributes["wibor"] is None  # bez daty zmiany oprocentowania nie ma prognozy
    assert ent.attributes["installments_left"] == 10 and ent.attributes["rate"] == "6.00"


def test_resets_cycle_every_three_months_from_one_known_date() -> None:
    anchor = date(2026, 9, 9)
    assert loan.resets(anchor, date(2026, 10, 12)) == (date(2026, 9, 9), date(2026, 12, 9))
    assert loan.resets(anchor, date(2026, 12, 9)) == (date(2026, 12, 9), date(2027, 3, 9))
    assert loan.resets(anchor, date(2026, 12, 8)) == (date(2026, 9, 9), date(2026, 12, 9))
    assert loan.resets(anchor, date(2026, 8, 1)) == (date(2026, 6, 9), date(2026, 9, 9))


def quotes(conn: sqlite3.Connection, by_day: dict[str, str], key: str = "wibor") -> None:
    db.kv_set(conn, key, {"quotes": by_day})


def test_forecast_reprices_first_installment_after_reset(conn: sqlite3.Connection) -> None:
    lo = loan.get(conn, make(conn, rate_reset_date="2026-03-09"))
    quotes(conn, {"2026-04-14": "5.00"})
    today = date(2026, 4, 15)
    fc = loan_sim.forecast(conn, lo, today)
    assert fc is not None and not fc.final and fc.reset == date(2026, 6, 9)
    rows = loan.schedule(lo)
    may = next(r for r in rows if r.day == date(2026, 5, 20))
    assert fc.rate == Decimal(7) and fc.current == rows[3].payment
    assert fc.installment == loan._annuity(may.balance, Decimal(7), 8)  # raty VI–I
    assert fc.delta > 0


def test_forecast_is_final_once_fixing_day_passed(conn: sqlite3.Connection) -> None:
    lo = loan.get(conn, make(conn, rate_reset_date="2026-03-09"))
    quotes(conn, {"2026-06-04": "5.50", "2026-06-05": "4.00"})  # 4.06 = 3 dni robocze przed 9.06
    fc = loan_sim.forecast(conn, lo, date(2026, 6, 5))
    assert fc is not None and fc.final and fc.wibor == Decimal("5.50")
    assert fc.quote_day == date(2026, 6, 4)


def test_pending_until_loan_is_updated_after_reset(conn: sqlite3.Connection) -> None:
    make_id = make(conn, rate_reset_date="2026-03-09")
    quotes(conn, {"2026-06-04": "5.50"})
    today = date(2026, 6, 12)
    p = loan_sim.pending(conn, loan.get(conn, make_id), today)
    assert p is not None and p.final and p.reset == date(2026, 6, 9) and p.rate == Decimal("7.5")
    assert loan_sim.forecast(conn, loan.get(conn, make_id), today) is None  # czeka na korektę
    make(
        conn,
        loan_id=make_id,
        principal_date="2026-06-10",
        principal="90000",
        reference_rate="5.5",
        rate_reset_date="2026-03-09",
    )
    assert loan_sim.pending(conn, loan.get(conn, make_id), today) is None


def test_no_forecast_without_reset_date_or_quotes(conn: sqlite3.Connection) -> None:
    assert loan_sim.forecast(conn, loan.get(conn, make(conn)), date(2026, 4, 15)) is None
    lo = loan.get(conn, make(conn, name="B", rate_reset_date="2026-03-09"))
    assert loan_sim.forecast(conn, lo, date(2026, 4, 15)) is None


def test_entity_carries_wibor_forecast(conn: sqlite3.Connection) -> None:
    make(conn, rate_reset_date="2026-03-09")
    quotes(conn, {"2026-04-14": "5.00"})
    (ent,) = ha_publisher.loan_entities(conn, date(2026, 4, 15))
    assert ent.attributes["wibor"] == "5.00" and ent.attributes["next_reset"] == "2026-06-09"
    assert ent.attributes["wibor_date"] == "2026-04-14" and ent.attributes["forecast_installment"]


def test_reset_push_goes_out_the_day_after_once_and_only_when_rate_changed(
    conn: sqlite3.Connection,
) -> None:
    make(conn, rate_reset_date="2026-09-09")
    quotes(conn, {"2026-12-04": "5.00"})  # 4.12 = 3 dni robocze przed 9.12
    snap = Snapshot(conn)

    def kinds(day: int, hour: int = 7) -> list[str]:
        return [
            m.kind for m in summary.due(snap, datetime(2026, 12, day, hour)) if "loan" in m.kind
        ]

    assert kinds(9) == [] and kinds(10, 6) == []  # w dniu zmiany i przed 7:00 jeszcze nie
    (msg,) = [m for m in summary.due(snap, datetime(2026, 12, 10, 7)) if "loan" in m.kind]
    assert msg.period == "2026-12-09" and "5,00%" in msg.text and "7,00%" in msg.text
    assert "zamiast" in msg.text
    summary.mark_sent(conn, msg)
    assert kinds(10) == [] and kinds(11) == []  # raz na zmianę
    quotes(conn, {"2026-12-04": "4.00"})
    db.kv_set(conn, summary.SENT_KEY, {})
    assert kinds(10) == []  # WIBOR bez zmiany — bez powiadomienia


def test_reset_push_is_not_late_forever(conn: sqlite3.Connection) -> None:
    make(conn, rate_reset_date="2026-09-09")
    quotes(conn, {"2026-12-04": "5.00"})
    due = summary.due(Snapshot(conn), datetime(2026, 12, 13, 7))
    assert [m for m in due if "loan" in m.kind] == []  # po 3 dniach zostaje karta w dzwonku


def test_reset_card_in_bell_until_loan_updated(conn: sqlite3.Connection) -> None:
    lid = make(conn, rate_reset_date="2026-09-09")
    quotes(conn, {"2026-12-04": "5.00"})
    ctx = inbox.Context(datetime(2026, 12, 12, 8), Snapshot(conn))
    (card,) = inbox.loan_reset(conn, ctx, inbox.BalanceMemo())
    assert card.kind == "loan_reset" and card.link == f"/loan?edit={lid}#edit-loan"
    assert "nowe oprocentowanie 7,00%" in card.title
    make(
        conn,
        loan_id=lid,
        principal_date="2026-12-10",
        principal="50000",
        reference_rate="5",
        rate_reset_date="2026-09-09",
    )
    assert inbox.loan_reset(conn, ctx, inbox.BalanceMemo()) == []


def bank(c: sqlite3.Connection, **kw: object) -> loan.Loan:
    """Kredyt z konwencją POLSTR 1M (dni/365, rata w górę do złotówki), liczby zmyślone."""
    args: dict[str, object] = {
        "reference_index": "POLSTR1M",
        "principal": "120000",
        "principal_date": "2026-01-05",
        "reference_rate": "4",
        "margin": "2",
        "last_payment_date": "2027-01-20",
    }
    args.update(kw)
    return loan.get(c, make(c, **args))


def cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), ROUND_HALF_UP)


def test_index_sets_convention_defaults_and_they_can_be_overridden(
    conn: sqlite3.Connection,
) -> None:
    def convention(lo: loan.Loan) -> tuple[str, int, str, str]:
        return lo.reference_index, lo.reset_months, lo.day_count, lo.round_installment

    assert convention(loan.get(conn, make(conn))) == ("WIBOR3M", 3, "30E360", "0.01")
    assert convention(bank(conn, name="B")) == ("POLSTR1M", 1, "ACT365", "1")
    own = bank(conn, name="C", reset_months="3", day_count="30E360", round_installment="0.01")
    assert convention(own) == ("POLSTR1M", 3, "30E360", "0.01")
    empty = bank(conn, name="D", reset_months="", day_count="", round_installment="")
    assert convention(empty) == ("POLSTR1M", 1, "ACT365", "1")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reference_index", "LIBOR"),
        ("reset_months", "6"),
        ("day_count", "ACT360"),
        ("round_installment", "10"),
    ],
)
def test_save_rejects_unknown_convention(conn: sqlite3.Connection, field: str, value: str) -> None:
    with pytest.raises(loan.LoanError, match="Wybierz"):
        make(conn, **{field: value})
    assert loan.all_loans(conn) == []


def test_migration_keeps_old_behaviour_for_existing_loan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    every = db.migrations()
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.row_factory = sqlite3.Row
    monkeypatch.setattr(db, "migrations", lambda: every[:37])
    db.migrate(c)
    c.execute(
        "INSERT INTO loan (name, principal, principal_date, reference_rate, margin,"
        " installment_kind, last_payment_date, payment_day, created_at) VALUES"
        " ('Dom', '1000.00', '2026-01-20', '4.00', '2.00', 'equal', '2027-01-20', 20, 'x')"
    )
    monkeypatch.setattr(db, "migrations", lambda: every)
    db.migrate(c)
    lo = loan.get(c, 1)
    assert (lo.reference_index, lo.reset_months) == ("WIBOR3M", 3)
    assert (lo.day_count, lo.round_installment) == ("30E360", "0.01")
    assert lo.first_payment_date is None


def test_installment_rounds_up_to_whole_zloty(conn: sqlite3.Connection) -> None:
    # 120 000 zł, 6%, 12 rat: ze wzoru 10327,97 zł
    assert loan._annuity(Decimal(120000), Decimal(6), 12) == Decimal("10327.97")
    assert loan._annuity(Decimal(120000), Decimal(6), 12, "1") == Decimal("10328.00")
    assert loan._annuity(Decimal(1201), Decimal(0), 12, "1") == Decimal("101.00")
    assert loan._annuity(Decimal(1200), Decimal(0), 12, "1") == Decimal("100.00")
    rows = loan.schedule(bank(conn, principal_date="2026-01-20"))
    assert {r.payment for r in rows[:-1]} == {Decimal("10328.00")}


def test_act365_counts_real_days_and_closes_balance(conn: sqlite3.Connection) -> None:
    rows = loan.schedule(bank(conn, principal_date="2026-01-20"))
    # 31 dni (20.01 → 20.02), potem 28 dni (20.02 → 20.03)
    assert rows[0].interest == cents(Decimal(120000) * 6 * 31 / 36500)
    assert rows[0].principal == Decimal("10328.00") - rows[0].interest
    assert rows[1].interest == cents(rows[0].balance * 6 * 28 / 36500)
    assert rows[-1].balance == 0 and rows[-1].principal == rows[-2].balance
    assert sum(r.principal for r in rows) == Decimal("120000.00")


def test_act365_broken_first_period_repays_capital_of_a_full_month(
    conn: sqlite3.Connection,
) -> None:
    lo = bank(conn)  # kapitał na 5.01, pierwsza rata 20.01: 15 dni, 13 rat
    rows = loan.schedule(lo)
    level = loan._annuity(lo.principal, lo.rate, 13, "1")
    assert rows[0].day == date(2026, 1, 20)
    assert rows[0].interest == cents(Decimal(120000) * 6 * 15 / 36500)
    assert rows[0].principal == level - Decimal("600.00")  # 120 000 × 6% / 12
    assert rows[0].payment == rows[0].interest + level - Decimal("600.00") != level
    assert {r.payment for r in rows[1:-1]} == {level}
    assert rows[-1].balance == 0
    assert loan.summary(lo, rows, date(2026, 1, 10)).installment == rows[0].payment


def test_30e360_broken_first_period_still_pays_the_level(conn: sqlite3.Connection) -> None:
    lo = loan.get(conn, make(conn, principal_date="2026-01-05"))
    rows = loan.schedule(lo)
    assert rows[0].payment == rows[1].payment


@pytest.mark.parametrize("today", [date(2026, 1, 10), date(2026, 6, 25), date(2026, 12, 28)])
@pytest.mark.parametrize("kind", ["equal", "decreasing"])
def test_seeded_run_without_scenario_repeats_the_schedule(
    conn: sqlite3.Connection, today: date, kind: str
) -> None:
    lo = bank(conn, installment_kind=kind)
    rows = loan.schedule(lo)
    balance, prev, seed = loan_sim._start(lo, today)
    left = [r for r in rows if r.day > today]
    assert loan.run(lo, balance, prev, max(today, prev), None, seed) == left
    assert loan.run(lo, balance, prev, today, None, seed) == left


def test_forecast_current_skips_the_broken_first_payment(conn: sqlite3.Connection) -> None:
    lo = bank(conn, rate_reset_date="2025-12-20")
    quotes(conn, {"2026-01-09": "5.00"}, "polstr1m")
    fc = loan_sim.forecast(conn, lo, date(2026, 1, 10))
    assert fc is not None and fc.reset == date(2026, 1, 20)  # cykl co miesiąc
    rows = loan.schedule(lo)
    same_day = next(r for r in rows if r.day == date(2026, 2, 20))  # pierwsza po nowej stopie
    assert fc.current == same_day.payment != rows[0].payment


@pytest.mark.parametrize(
    ("index", "first_new"),
    [("WIBOR3M", date(2026, 3, 20)), ("POLSTR1M", date(2026, 4, 20))],
)
def test_new_rate_applies_by_index(conn: sqlite3.Connection, index: str, first_new: date) -> None:
    """WIBOR 3M: stopa z dnia raty za cały okres; POLSTR 1M: od okresu zaczętego w dniu zmiany."""
    lo = loan.get(conn, make(conn, reference_index=index, principal_date="2026-01-20"))
    base = loan.schedule(lo)
    scen = loan.Scenario(wibor_delta=Decimal(1), wibor_from=date(2026, 3, 20))
    new = loan.run(lo, lo.principal, lo.principal_date, lo.principal_date, scen)
    changed = [r.day for r, b in zip(new, base, strict=True) if r.interest != b.interest]
    assert changed[0] == first_new


def test_margin_change_in_polstr_also_waits_for_next_period(conn: sqlite3.Connection) -> None:
    lo = bank(conn, principal_date="2026-01-20")
    base = loan.schedule(lo)
    scen = loan.Scenario(margin=Decimal(3), margin_from=date(2026, 3, 20))
    new = loan.run(lo, lo.principal, lo.principal_date, lo.principal_date, scen)
    assert new[:2] == base[:2] and new[2].interest > base[2].interest


def test_resets_follow_the_cycle_length() -> None:
    anchor = date(2026, 9, 9)
    assert loan.resets(anchor, date(2026, 10, 12), 1) == (date(2026, 10, 9), date(2026, 11, 9))


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("3,12345", "3.12345"),
        ("3.123456", "3.12346"),
        ("4,2", "4.20"),
        ("4", "4.00"),
        ("3,12300", "3.123"),
        ("0", "0.00"),
        ("-0,000001", "0.00"),
    ],
)
def test_rates_keep_up_to_five_decimals(conn: sqlite3.Connection, typed: str, stored: str) -> None:
    lid = make(conn, reference_rate=typed, margin="1,5")
    row = conn.execute("SELECT reference_rate, margin FROM loan WHERE id = ?", (lid,)).fetchone()
    assert (row["reference_rate"], row["margin"]) == (stored, "1.50")


def test_rate_sum_has_no_surplus_zeros(conn: sqlite3.Connection) -> None:
    lo = loan.get(conn, make(conn, reference_rate="3,12345", margin="1,87655"))
    assert str(lo.rate) == "5.00"
    with pytest.raises(loan.LoanError, match="WIBOR"):
        make(conn, name="B", reference_rate="1e50")
    with pytest.raises(loan.LoanError, match="marżę"):
        make(conn, name="B", margin="NaN")


def test_late_first_installment_skips_earlier_payment_days(conn: sqlite3.Connection) -> None:
    lo = bank(conn, first_payment_date="2026-02-20")  # kapitał na 5.01: 46 dni, 12 rat zamiast 13
    assert lo.first_payment_date == date(2026, 2, 20)
    rows = loan.schedule(lo)
    level = loan._annuity(lo.principal, lo.rate, 12, "1")
    assert len(rows) == 12 and rows[0].day == date(2026, 2, 20)
    assert rows[0].interest == cents(Decimal(120000) * 6 * 46 / 36500)
    assert rows[0].principal == level - Decimal("600.00")
    assert rows[0].payment == rows[0].interest + level - Decimal("600.00")
    assert {r.payment for r in rows[1:-1]} == {level}
    assert rows[-1].day == date(2027, 1, 20) and rows[-1].balance == 0


@pytest.mark.parametrize("today", [date(2026, 1, 10), date(2026, 1, 25), date(2026, 6, 25)])
def test_seeded_run_with_late_first_installment_repeats_the_schedule(
    conn: sqlite3.Connection, today: date
) -> None:
    lo = bank(conn, first_payment_date="2026-02-20")
    balance, prev, seed = loan_sim._start(lo, today)
    left = [r for r in loan.schedule(lo) if r.day > today]
    assert loan.run(lo, balance, prev, max(today, prev), None, seed) == left


@pytest.mark.parametrize(
    ("first", "message"),
    [
        ("2026-01-21", "po dacie kapitału"),
        ("2027-02-20", "po ostatniej racie"),
        ("2026-02-19", "w dniu raty"),
        ("20.02", "datę pierwszej raty"),
    ],
)
def test_save_validates_first_installment(
    conn: sqlite3.Connection, first: str, message: str
) -> None:
    with pytest.raises(loan.LoanError, match=message):
        make(conn, first_payment_date=first)


def test_first_installment_day_is_clamped_or_the_last_one(conn: sqlite3.Connection) -> None:
    def first(**kw: object) -> date | None:
        return loan.get(conn, make(conn, **kw)).first_payment_date

    assert first(payment_day="31", first_payment_date="2026-02-28") == date(2026, 2, 28)
    assert first(name="B", last_payment_date="2026-03-04", first_payment_date="2026-03-04") == date(
        2026, 3, 4
    )
    assert first(name="C", first_payment_date="") is None


def test_stale_first_installment_is_dropped_on_capital_correction(
    conn: sqlite3.Connection,
) -> None:
    lid = make(conn, first_payment_date="2026-03-20")
    make(conn, loan_id=lid, principal_date="2026-03-20", first_payment_date="2026-03-20")
    assert loan.get(conn, lid).first_payment_date is None


def test_new_or_changed_bad_first_installment_is_still_an_error(
    conn: sqlite3.Connection,
) -> None:
    lid = make(conn, first_payment_date="2026-03-20")
    with pytest.raises(loan.LoanError, match=r"po dacie kapitału\.$"):
        make(conn, loan_id=lid, principal_date="2026-04-20", first_payment_date="2026-04-20")
    assert loan.get(conn, lid).first_payment_date == date(2026, 3, 20)
    with pytest.raises(loan.LoanError, match="po dacie kapitału"):
        make(conn, name="B", first_payment_date="2026-01-20")


@pytest.mark.parametrize("day", ["2026-02-18", "2026-02-21"])
def test_polstr_change_date_must_be_on_the_payment_day(conn: sqlite3.Connection, day: str) -> None:
    with pytest.raises(loan.LoanError, match="w dniu raty"):
        bank(conn, rate_reset_date=day)
    assert loan.all_loans(conn) == []
    assert bank(conn, rate_reset_date="2026-02-20").rate_reset_date == date(2026, 2, 20)
    make(conn, name="W", rate_reset_date=day)  # WIBOR 3M bez tego wymogu


def test_set_series_rejects_series_of_another_active_loan(conn: sqlite3.Connection) -> None:
    first, second = make(conn), make(conn, name="Drugi")
    sid = _series(conn)
    loan.set_series(conn, first, sid)
    loan.set_series(conn, first, sid)  # ponowny zapis tego samego kredytu
    with pytest.raises(loan.LoanError, match="„Dom”"):
        loan.set_series(conn, second, sid)
    assert loan.get(conn, second).series_id is None
    loan.archive(conn, first)
    loan.set_series(conn, second, sid)
    assert loan.get(conn, second).series_id == sid
