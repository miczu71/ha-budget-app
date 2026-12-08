"""Terminy i statusy serii w miesiącu (M5b E2) — czysta logika, bez bazy."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from budget import forecast
from budget.categorize.rules import Conditions
from budget.recurring import schedule as sch
from budget.recurring.series import Candidate, Series

OCT = date(2026, 10, 1)


def make(
    sid: int = 1,
    cadence: str = "M",
    anchor: int | None = 10,
    amount: str = "100.00",
    direction: str = "out",
    status: str = "active",
) -> Series:
    return Series(
        id=sid,
        name=f"Seria {sid}",
        direction=direction,
        cadence=cadence,
        conditions=Conditions(direction=direction),
        expected_amount=Decimal(amount),
        tolerance=Decimal("5.00"),
        anchor_day=anchor,
        status=status,
        origin="manual",
        group_key=None,
        created_at="2026-01-01T00:00:00",
        decided_at=None,
    )


def make_event(sid: int, day: int, amount: str, status: str = sch.EXPECTED) -> forecast.Event:
    """Zdarzenie prognozy w październiku 2026; znak kwoty wyznacza kierunek serii."""
    value = Decimal(amount)
    d = date(2026, 10, day)
    series = make(sid, amount=str(abs(value)), direction="in" if value > 0 else "out")
    return forecast.Event(d, sch.Due(series, d, status), value)


def tx(tid: int, day: date, amount: str = "-100.00") -> Candidate:
    facts: Any = None
    return Candidate(tid, day, Decimal(amount), "Sprzedawca", "opis", facts)


def view(series: list[Series], txns: dict[int, list[Candidate]], today: date, month: date = OCT):
    return sch.month_view(series, txns, month, today)


def test_monthly_paid_expected_late() -> None:
    s = make(anchor=10)
    paid = view([s], {1: [tx(1, date(2026, 10, 9), "-101.00")]}, date(2026, 10, 20))
    assert [d.status for d in paid.rows] == [sch.PAID]
    assert paid.out_paid == Decimal("101.00") and paid.out_planned == 0
    assert view([s], {}, date(2026, 10, 12)).rows[0].status == sch.EXPECTED
    late = view([s], {}, date(2026, 10, 16))
    assert late.rows[0].status == sch.LATE and late.out_planned == Decimal("100.00")


def test_past_month_without_payment_is_missing_not_planned() -> None:
    v = view([make()], {}, date(2026, 11, 3))
    assert v.rows[0].status == sch.MISSING and v.out_planned == 0


def test_future_month_is_expected() -> None:
    v = view([make()], {}, date(2026, 10, 2), month=date(2026, 12, 1))
    assert v.rows[0].status == sch.EXPECTED and v.out_planned == Decimal("100.00")


def test_anchor_31_clamped_in_february() -> None:
    s = make(anchor=31)
    assert sch.due_date(s, [], date(2026, 2, 1)) == date(2026, 2, 28)


def test_payment_before_month_boundary_counts_to_due_month() -> None:
    s = make(anchor=1)
    early = tx(1, date(2026, 9, 30))
    assert view([s], {1: [early]}, date(2026, 10, 3)).rows[0].status == sch.PAID
    sept = view([s], {1: [early]}, date(2026, 10, 3), month=date(2026, 9, 1))
    assert sept.rows[0].status == sch.MISSING  # 30.09 należy do terminu 1.10, nie 1.09
    assert sept.count(sch.EXTRA) == 1 or sept.out_paid == 0


def test_second_payment_near_due_joins_it() -> None:
    s = make(anchor=2)
    txns = [tx(1, date(2026, 10, 2)), tx(2, date(2026, 10, 12), "-50.00")]
    v = view([s], {1: txns}, date(2026, 10, 30))
    assert [d.status for d in v.rows] == [sch.PAID]
    assert v.out_paid == Decimal("150.00")


def test_payment_outside_any_due_is_extra() -> None:
    s = make(cadence="Q", anchor=None)
    txns = [tx(1, date(2026, 9, 1), "-30.00"), tx(2, date(2026, 9, 28))]
    v = view([s], {1: txns}, date(2026, 9, 30), month=date(2026, 9, 1))
    assert [d.status for d in v.rows] == [sch.EXTRA, sch.PAID]
    assert v.out_paid == Decimal("130.00")


def test_quarterly_due_every_third_month_from_last_occurrence() -> None:
    s = make(cadence="Q", anchor=None)
    last = [tx(1, date(2026, 7, 15))]
    assert sch.due_date(s, last, date(2026, 10, 1)) == date(2026, 10, 15)
    assert sch.due_date(s, last, date(2026, 9, 1)) is None
    assert view([s], {1: last}, date(2026, 10, 5), month=date(2026, 9, 1)).rows == []


def test_quarterly_payment_slipping_into_next_month_leaves_no_missing_due() -> None:
    s = make(cadence="Q", anchor=None)
    first, slipped = tx(1, date(2026, 5, 27)), tx(2, date(2026, 9, 1))
    today = date(2026, 9, 3)
    aug = date(2026, 8, 1)
    assert view([s], {1: [first]}, date(2026, 8, 28), month=aug).rows[0].status == sch.EXPECTED
    assert view([s], {1: [first, slipped]}, today, month=aug).rows == []
    sept = view([s], {1: [first, slipped]}, today, month=date(2026, 9, 1))
    assert [(d.due, d.status) for d in sept.rows] == [(date(2026, 9, 1), sch.PAID)]
    history = sch.history(s, [first, slipped], today)
    assert [d.status for d in history] == [sch.PAID, sch.PAID]


def test_quarterly_payment_far_after_due_keeps_the_missing_due() -> None:
    s = make(cadence="Q", anchor=None)
    txns = [tx(1, date(2026, 5, 10)), tx(2, date(2026, 9, 1))]  # 22 dni po terminie 10.08
    aug = view([s], {1: txns}, date(2026, 9, 3), month=date(2026, 8, 1))
    assert [d.status for d in aug.rows] == [sch.MISSING]


def test_yearly_without_history_has_no_due() -> None:
    s = make(cadence="Y", anchor=None)
    assert sch.due_date(s, [], OCT) is None
    assert view([s], {}, date(2026, 10, 5)).rows == []
    hist = [tx(1, date(2025, 10, 20))]
    assert sch.due_date(s, hist, OCT) == date(2026, 10, 20)


def test_only_active_series_and_direction_split() -> None:
    inc = make(2, direction="in", amount="5000.00", anchor=24)
    off = make(3, status="ended")
    v = view([make(), inc, off], {}, date(2026, 10, 2))
    assert [d.series.id for d in v.rows] == [1, 2]
    assert v.out_planned == Decimal("100.00") and v.in_planned == Decimal("5000.00")
    assert v.in_received == 0


def test_override_moves_due_and_matches_payment_to_new_day() -> None:
    s = make(anchor=24, amount="9000.00", direction="in")
    moved = {(1, "2026-10"): date(2026, 10, 23)}
    v = sch.month_view([s], {}, OCT, date(2026, 10, 9), overrides=moved)
    assert [(d.due, d.status, d.manual) for d in v.rows] == [
        (date(2026, 10, 23), sch.EXPECTED, True)
    ]
    paid = sch.month_view(
        [s], {1: [tx(1, date(2026, 10, 23), "9000.00")]}, OCT, date(2026, 10, 25), overrides=moved
    )
    assert [(d.due, d.status) for d in paid.rows] == [(date(2026, 10, 23), sch.PAID)]
    other = sch.month_view([s], {}, date(2026, 11, 1), date(2026, 10, 9), overrides=moved)
    assert other.rows[0].due == date(2026, 11, 24)  # nadpisanie dotyczy tylko swojego miesiąca
    assert not other.rows[0].manual


# --- start serii i kwota z harmonogramu kredytu (M41 E3) ----------------------------------------


def test_no_due_before_start_month() -> None:
    s = replace(make(anchor=10), start_month=date(2026, 11, 1))
    assert sch.due_date(s, [], OCT) is None
    assert sch.due_date(s, [], date(2026, 11, 1)) == date(2026, 11, 10)
    assert view([s], {}, date(2026, 10, 20)).rows == []
    assert sch.next_due(s, [], date(2026, 10, 1)) == date(2026, 11, 10)
    paid = [tx(1, date(2026, 11, 10))]
    assert [d.due for d in sch.history(s, paid, date(2026, 11, 20))] == [date(2026, 11, 10)]


PLAN = {1: {date(2026, 10, 1): Decimal("80.00"), date(2026, 11, 1): Decimal("120.00")}}


@pytest.mark.parametrize(
    ("month", "amount"),
    [
        (date(2026, 9, 1), "80.00"),  # przed pierwszym wierszem
        (date(2026, 10, 1), "80.00"),
        (date(2026, 11, 1), "120.00"),
        (date(2026, 12, 1), "100.00"),  # po ostatnim: kwota serii
    ],
)
def test_loan_month_amount_replaces_expected(month: date, amount: str) -> None:
    v = sch.month_view([make(), make(2)], {}, month, month, plans=PLAN)
    assert [d.series.expected_amount for d in v.rows] == [Decimal(amount), Decimal("100.00")]
