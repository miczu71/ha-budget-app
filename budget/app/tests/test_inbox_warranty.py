"""Gwarancje i zaległe zwroty w dzwonku (M40 E2)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal

from budget import inbox, refunds, warranty
from budget.money import pl
from budget.snapshot import Snapshot

from .test_categorize_engine import add, conn
from .test_warranty import bought, inv

__all__ = ["conn"]

NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)


def cards(c: sqlite3.Connection, provider: inbox.Provider) -> list[inbox.Item]:
    return provider(c, inbox.Context(NOW, Snapshot(c)), inbox.BalanceMemo())


def accepted(c: sqlite3.Connection, day: str, number: str = "FV/TEST/1/26") -> int:
    """Aktywna gwarancja na miesiąc od `day`."""
    bought(c, inv(c, number), day=day)
    warranty.propose(c)
    (found,) = [w for w in warranty.listing(c) if w.status == "proposed"]
    warranty.accept(c, found.id, 1)
    return found.id


def overdue(c: sqlite3.Connection, due: date, merchant: str | None = "Sklep X") -> int:
    txn_id = add(c, "-120.00", description=f"zakup {due}", day="2026-09-01", merchant=merchant)
    return refunds.expect(c, txn_id, Decimal("100.00"), date(2026, 9, 2), due)


# --- propozycje gwarancji --------------------------------------------------------------------


def test_proposals_one_card_with_count(conn: sqlite3.Connection) -> None:
    for number in ("A/1", "A/2"):
        bought(conn, inv(conn, number))
    warranty.propose(conn)

    (card,) = cards(conn, inbox.warranty_proposals)

    assert card.kind == "warranty_proposals"
    assert card.title == "Gwarancje do potwierdzenia: 2"
    assert (card.count, card.link, card.severity) == (2, "/faktury/gwarancje", "info")


def test_no_proposals_no_card(conn: sqlite3.Connection) -> None:
    accepted(conn, "2026-09-10")

    assert cards(conn, inbox.warranty_proposals) == []


# --- kończące się gwarancje ------------------------------------------------------------------


def test_ending_card_per_warranty(conn: sqlite3.Connection) -> None:
    first = accepted(conn, "2026-09-11", "A/1")  # koniec 11.10
    second = accepted(conn, "2026-09-02", "A/2")  # koniec 02.10

    found = cards(conn, inbox.warranty_ending)

    assert [c.kind for c in found] == [f"warranty_ending:{second}", f"warranty_ending:{first}"]
    assert found[1].title == "Kończy się gwarancja: Sklep X (11.10.2026)"
    assert (found[1].count, found[1].link, found[1].severity) == (1, "/faktury/gwarancje", "info")
    assert "za 10 dni" in found[1].detail
    assert pl(500, "PLN") in found[1].detail
    assert "jutro" in found[0].detail


def test_ending_far_away_has_no_card(conn: sqlite3.Connection) -> None:
    accepted(conn, "2026-10-01")  # koniec 01.11, za 31 dni

    assert cards(conn, inbox.warranty_ending) == []


# --- zaległe zwroty --------------------------------------------------------------------------


def test_refund_overdue_card(conn: sqlite3.Connection) -> None:
    refund_id = overdue(conn, date(2026, 9, 30))

    (card,) = cards(conn, inbox.refund_overdue)

    assert card.kind == f"refund_overdue:{refund_id}"
    assert card.title == f"Brak zwrotu: Sklep X, {pl(100, 'PLN')} (termin 30.09.2026)"
    assert (card.count, card.link, card.severity) == (1, "/faktury/zwroty", "warn")
    assert card.detail


def test_refund_overdue_without_seller_in_its_currency(conn: sqlite3.Connection) -> None:
    txn_id = add(conn, "-40.00", day="2026-09-01", currency="EUR")
    refunds.expect(conn, txn_id, None, date(2026, 9, 2), date(2026, 9, 20))

    (card,) = cards(conn, inbox.refund_overdue)

    assert card.title == f"Brak zwrotu: bez nazwy, {pl(40, 'EUR')} (termin 20.09.2026)"


def test_refund_due_today_or_closed_has_no_card(conn: sqlite3.Connection) -> None:
    overdue(conn, date(2026, 10, 1))
    assert cards(conn, inbox.refund_overdue) == []
    refunds.close(conn, overdue(conn, date(2026, 9, 29), "Sklep Y"))
    assert cards(conn, inbox.refund_overdue) == []


def test_providers_are_in_the_bell(conn: sqlite3.Connection) -> None:
    accepted(conn, "2026-09-10", "A/1")
    bought(conn, inv(conn, "A/2"))
    warranty.propose(conn)
    overdue(conn, date(2026, 9, 29))

    kinds = {i.kind.split(":")[0] for i in inbox.items(Snapshot(conn), NOW, inbox.BalanceMemo())}

    assert {"warranty_proposals", "warranty_ending", "refund_overdue"} <= kinds
    after = inbox.PROVIDERS.index(inbox.invoice_stale) + 1
    assert inbox.PROVIDERS[after : after + 3] == (
        inbox.warranty_proposals,
        inbox.warranty_ending,
        inbox.refund_overdue,
    )
