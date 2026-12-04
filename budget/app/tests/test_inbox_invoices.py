"""Faktury w dzwonku (M37 E6)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from budget import inbox
from budget.money import pl
from budget.snapshot import Snapshot

from .test_categorize_engine import add, conn
from .test_forecast_invoices import inv, link

__all__ = ["conn"]

NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)


def cards(c: sqlite3.Connection) -> list[inbox.Item]:
    return inbox.invoice_cards(c, inbox.Context(NOW, Snapshot(c)), inbox.BalanceMemo())


def test_new_invoice(conn: sqlite3.Connection) -> None:
    invoice_id = inv(conn, "300.00", "2026-10-20")

    (card,) = cards(conn)

    assert card.kind == f"invoice_new:{invoice_id}"
    assert card.title == f"Nowa faktura Tauron: {pl(300, 'PLN')} (termin 20.10.2026)"
    assert (card.severity, card.link, card.count) == ("info", "/faktury", 1)
    assert "FV/TEST" not in card.title + card.detail


def test_due_soon_is_warning(conn: sqlite3.Connection) -> None:
    inv(conn, due_on="2026-10-04", number="FV/TEST/1")
    inv(conn, due_on="2026-10-05", number="FV/TEST/2")
    inv(conn, due_on="2026-10-01", number="FV/TEST/3")

    found = {c.title[-11:-1]: c.severity for c in cards(conn)}

    assert found == {"01.10.2026": "warn", "04.10.2026": "warn", "05.10.2026": "info"}
    assert all(c.title.startswith("Nowa faktura") for c in cards(conn))


def test_overdue_replaces_new(conn: sqlite3.Connection) -> None:
    invoice_id = inv(
        conn, due_on="2026-09-30", source="mpwik", status="czesciowo", due_amount="12.50"
    )

    (card,) = cards(conn)

    assert card.kind == f"invoice_overdue:{invoice_id}"
    assert card.title == f"Faktura po terminie MPWiK: {pl(12.5, 'PLN')} (termin 30.09.2026)"
    assert card.severity == "warn"


def test_without_due_date(conn: sqlite3.Connection) -> None:
    inv(conn, "40.00", None)

    (card,) = cards(conn)

    assert card.title == f"Nowa faktura Tauron: {pl(40, 'PLN')}"
    assert card.severity == "info"


def test_same_amount_and_due_keeps_separate_keys(conn: sqlite3.Connection) -> None:
    inv(conn, number="FV/TEST/1")
    inv(conn, number="FV/TEST/2")

    assert len({c.key for c in cards(conn)}) == 2


def test_settled_invoices_have_no_cards(conn: sqlite3.Connection) -> None:
    inv(conn, number="FV/TEST/1", status="oplacona")
    inv(conn, number="FV/TEST/2", status="w_toku", due_on="2026-09-01")
    inv(conn, number="FV/TEST/3", due_amount="0")
    linked = inv(conn, number="FV/TEST/4")
    link(conn, add(conn, "TAURON", "-300.00"), linked)

    assert cards(conn) == []


def test_registered_in_bell(conn: sqlite3.Connection) -> None:
    inv(conn)

    found = inbox.items(Snapshot(conn), NOW, inbox.BalanceMemo())

    assert any(i.kind.startswith("invoice_") for i in found)


def test_partial_linked_to_smaller_payment_stays_in_bell(conn: sqlite3.Connection) -> None:
    invoice_id = inv(conn, "300.00", "2026-09-30", status="czesciowo", due_amount="180.00")
    link(conn, add(conn, "-120.00", "transfer_out", "TAURON"), invoice_id)

    (card,) = cards(conn)

    assert card.title == f"Faktura po terminie Tauron: {pl(180, 'PLN')} (termin 30.09.2026)"


def test_invoice_missing_from_source_has_no_card(conn: sqlite3.Connection) -> None:
    inv(conn)
    conn.execute("UPDATE invoice SET missing_since = '2026-09-30T10:00:00+00:00'")

    assert cards(conn) == []
