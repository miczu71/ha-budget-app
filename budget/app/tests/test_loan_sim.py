"""Kalkulator scenariuszy kredytu (M9 E3a)."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

import pytest

from budget import ha_publisher, inbox, loan, loan_bank, loan_sim, savings, summary
from budget.loan import Scenario
from budget.snapshot import Snapshot

from .test_categorize_engine import conn
from .test_loan import bank, make, quotes

__all__ = ["conn"]

TODAY = date(2026, 6, 25)  # po 5 ratach z 12 (20.02–20.06): 7 rat przed nami
ZERO = Decimal("0.00")
NO_SAVINGS = loan_sim.account_for(None)  # konto bez stóp: 0%


def lo_of(conn: sqlite3.Connection, **kw: object) -> loan.Loan:
    return loan.get(conn, make(conn, **kw))


def test_run_without_changes_matches_base_schedule(conn: sqlite3.Connection) -> None:
    lo = lo_of(conn)
    base = loan.schedule(lo)
    sim = loan_sim.simulate(lo, Scenario(), TODAY, NO_SAVINGS)
    assert sim is not None
    assert sim.base.rows == sim.scen.rows == [r for r in base if r.day > TODAY]
    assert sim.gain == 0 and sim.interest_saved == 0


@pytest.mark.parametrize("kind", ["equal", "decreasing"])
def test_lump_shorten_keeps_payment_and_ends_earlier(conn: sqlite3.Connection, kind: str) -> None:
    lo = lo_of(conn, installment_kind=kind)
    sim = loan_sim.simulate(lo, Scenario(lump=Decimal(20000)), TODAY, NO_SAVINGS)
    assert sim is not None
    first, then = sim.scen.rows[0], sim.base.rows[0]
    assert (
        (first.payment == then.payment) if kind == "equal" else (first.principal == then.principal)
    )
    assert sim.scen.payoff < sim.base.payoff and len(sim.scen.rows) < len(sim.base.rows)
    assert sim.interest_saved > 0 and sim.scen.rows[-1].balance == 0


@pytest.mark.parametrize("kind", ["equal", "decreasing"])
def test_lump_lower_keeps_term_and_cuts_payment(conn: sqlite3.Connection, kind: str) -> None:
    lo = lo_of(conn, installment_kind=kind)
    scen = Scenario(lump=Decimal(20000), variant="lower")
    sim = loan_sim.simulate(lo, scen, TODAY, NO_SAVINGS)
    assert sim is not None and sim.scen.payoff == sim.base.payoff
    assert sim.scen.installment < sim.base.installment and sim.interest_saved > 0
    shorter = loan_sim.simulate(lo, Scenario(lump=Decimal(20000)), TODAY, NO_SAVINGS)
    assert shorter is not None and shorter.interest_saved >= sim.interest_saved


def test_monthly_extra_shortens_and_closes(conn: sqlite3.Connection) -> None:
    lo = lo_of(conn)
    sim = loan_sim.simulate(lo, Scenario(monthly=Decimal(5000)), TODAY, NO_SAVINGS)
    assert sim is not None and sim.scen.payoff < sim.base.payoff
    assert sim.scen.rows[-1].balance == 0 and all(r.extra <= 5000 for r in sim.scen.rows)


def test_wibor_up_raises_equal_installment_and_interest(conn: sqlite3.Connection) -> None:
    lo = lo_of(conn)
    plain = loan_sim.simulate(lo, Scenario(), TODAY, NO_SAVINGS)
    up = loan_sim.simulate(lo, Scenario(wibor_delta=Decimal(1)), TODAY, NO_SAVINGS)
    assert plain is not None and up is not None
    assert up.base.installment > plain.base.installment and up.base.interest > plain.base.interest
    assert up.loan_rate == Decimal("7.00")
    # zmiana od przyszłej daty nie rusza najbliższej raty
    later = Scenario(wibor_delta=Decimal(1), wibor_from=date(2026, 9, 1))
    late = loan_sim.simulate(lo, later, TODAY, NO_SAVINGS)
    assert late is not None and late.base.rows[0] == plain.base.rows[0]
    assert late.base.rows[-1].payment != plain.base.rows[-1].payment


def test_margin_change_applies_from_date(conn: sqlite3.Connection) -> None:
    lo = lo_of(conn)
    scen = Scenario(margin=Decimal(1), margin_from=date(2026, 8, 1))
    sim = loan_sim.simulate(lo, scen, TODAY, NO_SAVINGS)
    plain = loan_sim.simulate(lo, Scenario(), TODAY, NO_SAVINGS)
    assert sim is not None and plain is not None
    assert sim.base.rows[0] == plain.base.rows[0] and sim.base.interest < plain.base.interest


def test_gain_is_interest_saved_in_horizon_when_savings_pay_nothing(
    conn: sqlite3.Connection,
) -> None:
    lo = lo_of(conn)
    sim = loan_sim.simulate(lo, Scenario(lump=Decimal(20000)), TODAY, NO_SAVINGS, months=4)
    assert sim is not None
    inside = [r for r in sim.base.rows if r.day <= sim.horizon_end]
    saved = sum(r.interest for r in inside) - sum(
        r.interest for r in sim.scen.rows if r.day <= sim.horizon_end
    )
    assert sim.gain == saved and sim.gain > 0


def test_verdict_flips_with_savings_rate(conn: sqlite3.Connection) -> None:
    lo = lo_of(conn, last_payment_date="2036-01-20")  # długi kredyt, 6% rocznie
    scen = Scenario(lump=Decimal(50000))
    low = loan_sim.simulate(lo, scen, TODAY, loan_sim.account_for(None, Decimal(3)), months=60)
    high = loan_sim.simulate(lo, scen, TODAY, loan_sim.account_for(None, Decimal(9)), months=60)
    assert low is not None and high is not None
    assert low.gain > 0 > high.gain
    assert low.savings_net == Decimal(3) * Decimal("0.81")


def test_always_promo_extends_promo_rate_past_its_end() -> None:
    real = savings.Account(
        1,
        "Profit",
        "0" * 26,
        ZERO,
        date(2026, 1, 1),
        Decimal("0.5"),
        Decimal("5.25"),
        Decimal(200000),
        date(2026, 9, 1),
    )
    off = loan_sim.account_for(real)
    on = loan_sim.account_for(real, always_promo=True)
    assert savings.daily(off, Decimal(10000), date(2026, 12, 1)) < savings.daily(
        on, Decimal(10000), date(2026, 12, 1)
    )
    assert loan_sim.account_for(real, Decimal(4), True).promo_rate is None  # wpisana stopa wygrywa


def test_variants_table_rows_and_ordering(conn: sqlite3.Connection) -> None:
    lo = lo_of(conn)
    table = loan_sim.variants(lo, Scenario(lump=Decimal(20000)), TODAY)
    assert [d for d, *_ in table] == [Decimal(k) for k in range(-2, 3)]
    for _, plain, shorten, lower in table:
        assert shorten.payoff < plain.payoff and lower.installment < plain.installment
    assert table[4][1].interest > table[0][1].interest  # wyższy WIBOR = więcej odsetek


def test_variants_step_scales_deltas(conn: sqlite3.Connection) -> None:
    table = loan_sim.variants(lo_of(conn), Scenario(), TODAY, Decimal("0.25"))
    assert [d for d, *_ in table] == [Decimal(k) / 4 for k in range(-2, 3)]


def test_paid_off_loan_has_no_simulation(conn: sqlite3.Connection) -> None:
    assert loan_sim.simulate(lo_of(conn), Scenario(), date(2027, 6, 1), NO_SAVINGS) is None


@pytest.mark.parametrize("variant", ["shorten", "lower"])
@pytest.mark.parametrize("over", ["lump", "monthly"])
def test_act365_overpayment_in_both_variants(
    conn: sqlite3.Connection, variant: str, over: str
) -> None:
    lo = bank(conn)
    amount = Decimal(20000 if over == "lump" else 3000)
    scen = Scenario(variant=variant, **{over: amount})
    sim = loan_sim.simulate(lo, scen, TODAY, NO_SAVINGS)
    assert sim is not None and sim.interest_saved > 0
    rows = sim.scen.rows
    assert rows[-1].balance == 0
    paid = sum(r.principal + r.extra for r in rows) + scen.lump
    assert paid == loan_sim._start(lo, TODAY)[0]
    assert all(r.level is not None and r.level % 1 == 0 for r in rows)  # pełne złote
    if variant == "shorten":
        assert sim.scen.payoff < sim.base.payoff
        assert rows[0].level == sim.base.rows[0].level
    else:
        assert rows[-1].level < sim.base.rows[-1].level
        # miesięczne nadpłaty mogą spłacić całość przed terminem także przy niższej racie
        assert over == "monthly" or sim.scen.payoff == sim.base.payoff


def polstr(conn: sqlite3.Connection, **kw: object) -> loan.Loan:
    args: dict[str, object] = {"principal_date": "2026-01-20", "rate_reset_date": "2026-02-20"}
    args.update(kw)
    return bank(conn, **args)


def test_polstr_new_installment_is_the_first_period_starting_at_reset(
    conn: sqlite3.Connection,
) -> None:
    lo = polstr(conn)
    quotes(conn, {"2026-04-20": "5.00000"}, "polstr1m")
    fc = loan_sim.pending(conn, lo, date(2026, 4, 20))
    assert fc is not None and fc.final and fc.reset == date(2026, 4, 20)
    assert str(fc.rate) == "7.00" and fc.index == "POLSTR1M"
    # na dzień przed zmianą: rata z 20.04 ma starą stopę, nowa dopiero z 20.05
    quotes(conn, {"2026-04-17": "5.00000"}, "polstr1m")
    fc = loan_sim.forecast(conn, lo, date(2026, 4, 19))
    assert fc is not None and not fc.final and fc.reset == date(2026, 4, 20)
    scen = Scenario(wibor_delta=Decimal(1), wibor_from=fc.reset)
    new = loan.run(lo, lo.principal, lo.principal_date, lo.principal_date, scen)
    april, may = (next(r for r in new if r.day == date(2026, m, 20)) for m in (4, 5))
    assert april.payment == fc.current and may.payment == fc.installment != fc.current


@pytest.mark.parametrize(
    ("quote_days", "today", "final"),
    [
        (("2026-04-20",), date(2026, 4, 20), True),  # notowanie z dnia fixingu
        (("2026-04-17",), date(2026, 4, 20), False),  # dzień fixingu trwa, notowanie starsze
        (("2026-04-17",), date(2026, 4, 21), False),  # nie wiadomo: święto czy nieudany odczyt
        (("2026-04-17", "2026-04-21"), date(2026, 4, 21), True),  # święto: bierzemy poprzednie
        (("2026-04-14", "2026-04-21"), date(2026, 4, 21), False),  # starsze niż LOOKBACK
    ],
)
def test_rate_is_final_only_with_quote_of_the_fixing_day(
    conn: sqlite3.Connection, quote_days: tuple[str, ...], today: date, final: bool
) -> None:
    lo = polstr(conn)
    quotes(conn, dict.fromkeys(quote_days, "5.00000"), "polstr1m")
    assert (loan_sim.pending(conn, lo, today) is not None) is final
    if not final:
        fc = loan_sim.forecast(conn, lo, today)
        assert fc is not None and not fc.final


def test_polstr_future_first_reset_has_nothing_pending(conn: sqlite3.Connection) -> None:
    lo = polstr(conn, principal_date="2026-01-05", rate_reset_date="2026-03-20")
    quotes(conn, {"2026-02-20": "5.00000"}, "polstr1m")
    today = date(2026, 2, 23)
    assert loan_sim.reset_dates(lo, today) == (None, date(2026, 3, 20))
    assert loan_sim.pending(conn, lo, today) is None
    fc = loan_sim.forecast(conn, lo, today)
    assert fc is not None and not fc.final and fc.reset == date(2026, 3, 20)
    fc = loan_sim.forecast(conn, lo, date(2026, 1, 10))
    assert fc is None  # brak notowań do tego dnia


def test_polstr_loan_gets_bell_push_and_entity_from_its_own_quotes(
    conn: sqlite3.Connection,
) -> None:
    polstr(conn)
    quotes(conn, {"2026-04-20": "9.00"})  # WIBOR nie dotyczy tego kredytu
    now = datetime(2026, 4, 21, 8)
    ctx = inbox.Context(now, Snapshot(conn))
    assert inbox.loan_reset(conn, ctx, inbox.BalanceMemo()) == []
    quotes(conn, {"2026-04-20": "3.12345"}, "polstr1m")
    (card,) = inbox.loan_reset(conn, ctx, inbox.BalanceMemo())
    assert card.kind == "loan_reset" and "5,12345%" in card.title
    assert card.detail.startswith("POLSTR 1M 3,12345% z 20.04")
    (msg,) = summary.loan_reset_messages(conn, now.date())
    assert "POLSTR 1M 3,12345%" in msg.text and "oprocentowanie 5,12345%" in msg.text
    (ent,) = ha_publisher.loan_entities(conn, now.date())
    assert ent.attributes["reference_index"] == "POLSTR1M"
    assert ent.attributes["wibor"] == "3.12345"


def test_overpay_gain_keeps_the_term_for_polstr(conn: sqlite3.Connection) -> None:
    lo = polstr(conn)
    today, lump = date(2026, 2, 1), Decimal(2000)
    lower = loan_sim.simulate(lo, Scenario(lump=lump, variant="lower"), today, NO_SAVINGS)
    assert lower is not None
    assert loan_sim.overpay_gain(lo, lump, today) == lower.interest_saved


@pytest.mark.parametrize(("quote_day", "final"), [("2026-03-04", True), ("2026-02-20", False)])
def test_wibor_ignores_a_quote_much_older_than_the_fixing_day(
    conn: sqlite3.Connection, quote_day: str, final: bool
) -> None:
    lo = loan.get(conn, make(conn, rate_reset_date="2026-03-09"))
    quotes(conn, {quote_day: "5.00"})
    assert (loan_sim.pending(conn, lo, date(2026, 4, 15)) is not None) is final


def test_untouched_scenario_matches_the_bank_schedule(conn: sqlite3.Connection) -> None:
    """Różnica raty w kalkulatorze porównuje z `loan.schedule`, więc przebieg bez zmian musi
    dawać te same kwoty."""
    lo = lo_of(conn)
    same = loan_sim.simulate(lo, Scenario(), TODAY, NO_SAVINGS)
    assert same is not None
    bank = {r.day: r for r in loan.schedule(lo)}
    assert same.scen.rows == [bank[r.day] for r in same.scen.rows]
    sim = loan_sim.simulate(lo, Scenario(monthly=Decimal("1000")), TODAY, NO_SAVINGS)
    assert sim is not None
    assert any(r.extra > 0 for r in sim.scen.rows)


def test_current_installment_is_the_same_payment_at_the_old_rate(
    conn: sqlite3.Connection,
) -> None:
    """Pierwsza rata z długim okresem nie jest punktem odniesienia dla nowej raty."""
    lo = polstr(conn, principal_date="2026-01-05", first_payment_date="2026-02-20")
    today = date(2026, 1, 30)
    quotes(conn, {"2026-01-29": "5.00000"}, "polstr1m")
    fc = loan_sim.forecast(conn, lo, today)
    rows = loan.schedule(lo)
    march = next(r for r in rows if r.day == date(2026, 3, 20))
    assert fc is not None and rows[0].payment != march.payment
    assert fc.current == march.payment


def test_current_installment_comes_from_the_bank_schedule(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    lo = polstr(conn)
    quotes(conn, {"2026-01-29": "5.00000"}, "polstr1m")
    bank_rows = [replace(r, interest=r.interest + 7) for r in loan.schedule(lo)]
    monkeypatch.setattr(loan_bank, "effective", lambda c, loan_: bank_rows)
    fc = loan_sim.forecast(conn, lo, date(2026, 1, 30))
    march = next(r for r in bank_rows if r.day == date(2026, 3, 20))
    assert fc is not None and fc.current == march.payment
