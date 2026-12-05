"""Karta „Przed odnowieniem” (M39 E3): roczna płatność cykliczna z kwotą i zmianą r/r."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal

from budget import inbox
from budget.categorize.rules import TextCondition
from budget.money import pl
from budget.recurring import schedule
from budget.recurring import series as S
from budget.recurring.series import Conditions
from budget.snapshot import Snapshot

from .test_categorize_engine import add, conn

__all__ = ["conn"]

NOW = datetime(2026, 12, 5, 8, tzinfo=UTC)
NAME = "Ubezpieczenie Testowe"
MERCHANT = "Ubezpieczenie"  # sprzedawca z pierwszego słowa nazwy (dopasowanie serii)
_fp = iter(range(10_000))


def _txn(conn: sqlite3.Connection, amount: str, day: str, merchant: str = MERCHANT) -> int:
    return add(
        conn,
        amount,
        "card",
        merchant,
        day=day,
        merchant=merchant,
        fingerprint=f"renewal-{next(_fp)}",
    )


def _series(
    conn: sqlite3.Connection,
    payments: list[tuple[str, str]],
    *,
    cadence: str = "Y",
    direction: str = "out",
    status: str = "active",
    name: str = NAME,
    anchor_day: int | None = None,
) -> int:
    sid = S.insert(
        conn,
        name=name,
        direction=direction,
        cadence=cadence,
        conditions=Conditions(
            text=(TextCondition("merchant", "equals", MERCHANT),),
            direction=direction,  # type: ignore[arg-type]
        ),
        expected=Decimal("600"),
        tolerance=Decimal("5"),
        anchor_day=anchor_day,
        status=status,
        origin="manual",
        key=None,
    )
    for day, amount in payments:
        _txn(conn, amount, day)
    return sid


def _cards(conn: sqlite3.Connection) -> list[inbox.Item]:
    return inbox.renewals(conn, inbox.Context(NOW, Snapshot(conn)), inbox.BalanceMemo())


def _pl(value: str) -> str:
    return pl(value, "PLN")


def test_no_series_no_card(conn: sqlite3.Connection) -> None:
    assert _cards(conn) == []


def test_due_in_30_days_gives_card(conn: sqlite3.Connection) -> None:
    _series(conn, [("2026-01-04", "-600.00")])

    (card,) = _cards(conn)

    assert card.title == f"Przed odnowieniem: {NAME} (04.01.2027)"
    assert card.detail == f"Termin za 30 dni. Ostatnio {_pl('600.00')}."
    assert card.link == "/recurring"
    assert card.severity == "info"
    assert card.count == 1


def test_due_in_31_days_no_card(conn: sqlite3.Connection) -> None:
    _series(conn, [("2026-01-05", "-600.00")])

    assert _cards(conn) == []


def test_due_today_gives_card(conn: sqlite3.Connection) -> None:
    _series(conn, [("2025-12-05", "-600.00")])

    (card,) = _cards(conn)

    assert card.title == f"Przed odnowieniem: {NAME} (05.12.2026)"
    assert card.detail == f"Termin dziś. Ostatnio {_pl('600.00')}."


def test_past_due_without_payment_no_card(conn: sqlite3.Connection) -> None:
    _series(conn, [("2025-11-20", "-600.00")])

    assert _cards(conn) == []


def test_paid_before_due_no_card(conn: sqlite3.Connection) -> None:
    # Płatność 8 dni przed terminem 2026-12-10 już zamyka ten cykl.
    _series(conn, [("2025-12-10", "-600.00"), ("2026-12-02", "-600.00")])

    assert _cards(conn) == []


def test_payment_near_moved_due_no_card(conn: sqlite3.Connection) -> None:
    # Ręczny termin 8.12 (od 2.12 zapłacono 6 dni wcześniej) — ten cykl już zamknięty.
    sid = _series(conn, [("2025-12-10", "-600.00"), ("2026-12-02", "-600.00")])
    schedule.set_override(conn, sid, date(2026, 12, 1), date(2026, 12, 8))

    assert _cards(conn) == []


def test_paid_today_no_card(conn: sqlite3.Connection) -> None:
    _series(conn, [("2025-12-05", "-600.00"), ("2026-12-05", "-600.00")])

    assert _cards(conn) == []


def test_passed_due_moved_later_in_month_gives_card(conn: sqlite3.Connection) -> None:
    # Termin z historii (2.12) minął, ręcznie przestawiony na 12.12.
    sid = _series(conn, [("2025-12-02", "-600.00")])
    schedule.set_override(conn, sid, date(2026, 12, 1), date(2026, 12, 12))

    (card,) = _cards(conn)

    assert card.title == f"Przed odnowieniem: {NAME} (12.12.2026)"


def test_single_payment_no_yoy_change(conn: sqlite3.Connection) -> None:
    _series(conn, [("2025-12-10", "-600.00")])

    (card,) = _cards(conn)

    assert card.detail == f"Termin za 5 dni. Ostatnio {_pl('600.00')}."


def test_yoy_increase(conn: sqlite3.Connection) -> None:
    _series(conn, [("2024-12-10", "-500.00"), ("2025-12-10", "-600.00")])

    (card,) = _cards(conn)

    assert card.detail == (
        f"Termin za 5 dni. Ostatnio {_pl('600.00')} — +{_pl('100.00')} (+20%) r/r."
    )


def test_yoy_decrease_uses_minus_sign(conn: sqlite3.Connection) -> None:
    _series(conn, [("2024-12-10", "-700.00"), ("2025-12-10", "-600.00")])

    (card,) = _cards(conn)

    assert card.detail == (
        f"Termin za 5 dni. Ostatnio {_pl('600.00')} — −{_pl('100.00')} (−14%) r/r."
    )


def test_yoy_unchanged(conn: sqlite3.Connection) -> None:
    _series(conn, [("2024-12-10", "-600.00"), ("2025-12-10", "-600.00")])

    (card,) = _cards(conn)

    assert card.detail == f"Termin za 5 dni. Ostatnio {_pl('600.00')} — bez zmian r/r."


def test_yoy_percent_rounds_half_up(conn: sqlite3.Connection) -> None:
    _series(conn, [("2024-12-10", "-800.00"), ("2025-12-10", "-900.00")])

    (card,) = _cards(conn)

    assert "(+13%)" in card.detail


def test_yoy_uses_latest_payment_at_least_270_days_before(conn: sqlite3.Connection) -> None:
    _series(
        conn,
        [("2023-12-10", "-400.00"), ("2024-12-10", "-500.00"), ("2025-12-10", "-600.00")],
    )

    (card,) = _cards(conn)

    assert card.detail == (
        f"Termin za 5 dni. Ostatnio {_pl('600.00')} — +{_pl('100.00')} (+20%) r/r."
    )


def test_two_payments_in_same_cycle_no_yoy(conn: sqlite3.Connection) -> None:
    _series(conn, [("2025-12-10", "-600.00"), ("2025-12-20", "-650.00")])

    (card,) = _cards(conn)

    assert card.title == f"Przed odnowieniem: {NAME} (20.12.2026)"
    assert card.detail == f"Termin za 15 dni. Ostatnio {_pl('650.00')}."


def test_monthly_series_no_card(conn: sqlite3.Connection) -> None:
    _series(
        conn,
        [("2026-11-10", "-600.00")],
        cadence="M",
        anchor_day=10,
    )

    assert _cards(conn) == []


def test_income_series_no_card(conn: sqlite3.Connection) -> None:
    _series(conn, [("2025-12-10", "600.00")], direction="in")

    assert _cards(conn) == []


def test_inactive_series_no_card(conn: sqlite3.Connection) -> None:
    _series(conn, [("2025-12-10", "-600.00")], status="proposed")

    assert _cards(conn) == []


def test_manual_override_changes_title(conn: sqlite3.Connection) -> None:
    sid = _series(conn, [("2025-12-10", "-600.00")])
    schedule.set_override(conn, sid, date(2026, 12, 1), date(2026, 12, 7))

    (card,) = _cards(conn)

    assert card.title == f"Przed odnowieniem: {NAME} (07.12.2026)"


def test_card_visible_in_items(conn: sqlite3.Connection) -> None:
    sid = _series(conn, [("2025-12-10", "-600.00")])

    found = inbox.items(Snapshot(conn), NOW, inbox.BalanceMemo())

    assert [i.kind for i in found if i.kind.startswith("renewal:")] == [f"renewal:{sid}"]


def test_payment_two_years_back_is_not_yoy(conn: sqlite3.Connection) -> None:
    _series(conn, [("2023-12-20", "-500.00"), ("2025-12-20", "-600.00")])

    (card,) = _cards(conn)

    assert "r/r" not in card.detail
