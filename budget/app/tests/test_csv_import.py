import sqlite3
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from budget import csv_import, invoices, ledger
from budget.csv_import import CsvFormatError, collapse, parse, unwrap
from budget.kinds import Kind

from .test_ledger import accounts, api, conn, csv_bytes, cur_row, tx

__all__ = ["accounts", "conn"]

FIXTURE = Path(__file__).parent / "fixtures" / "millenet_sample.csv"
HEADER = (
    '"Numer rachunku/karty","Data transakcji","Data rozliczenia","Rodzaj transakcji",'
    '"Na konto/Z konta","Odbiorca/Zleceniodawca","Opis","Obciążenia","Uznania","Saldo","Waluta"'
)
IBAN = "PL00 1111 2222 3333 4444 5555 6666"
CARD = "1234 XXXX XXXX 5678"


def make(*rows: str) -> bytes:
    return ("﻿" + "\r\n".join([HEADER, *rows]) + "\r\n").encode()


def row(*fields: str) -> str:
    return ",".join(f'"{f}"' for f in fields)


def test_fixture_parses() -> None:
    result = parse(FIXTURE.read_bytes())
    numbers = csv_import.numbers(result.rows)
    assert len(numbers) == 3
    assert sum(1 for n in numbers if n.startswith("PL")) == 1
    # wiersze karty bez kwoty (opłata 0) są pomijane, nie psują importu
    assert all(reason == "brak kwoty" for _, reason in result.skipped)
    assert len(result.skipped) == 2


def test_fixture_balance_is_continuous() -> None:
    rows = [r for r in parse(FIXTURE.read_bytes()).rows if not r.is_card]
    assert rows and csv_import.balance_breaks(rows) == []


def test_fixture_card_blocks_collapse() -> None:
    rows = [r for r in parse(FIXTURE.read_bytes()).rows if r.is_card]
    by_number: dict[str, list[csv_import.CsvRow]] = {}
    for r in rows:
        by_number.setdefault(r.number, []).append(r)
    assert len(by_number) == 2
    collapsed = collapse(by_number)
    assert len(collapsed) == len(rows) // 2


def test_header_is_validated() -> None:
    with pytest.raises(CsvFormatError):
        parse(b'"a","b"\r\n"1","2"\r\n')


def test_unwrap() -> None:
    seg44 = "A" * 43 + "B"  # 44 znaki: Millenet zjadł spację po segmencie
    seg45 = "C" * 45
    assert unwrap(f"{seg44}\xa0DALEJ") == f"{seg44} DALEJ"
    assert unwrap(f"{seg45}\xa0DALEJ") == f"{seg45}DALEJ"


def test_account_card_payment_row() -> None:
    desc = "LIDL UL. TESTOWA 5 TESTOWO POL\xa02026-09-29"
    data = make(
        row(
            IBAN,
            "2026-09-30",
            "2026-09-30",
            "ZAKUP - FIZ. UŻYCIE KARTY",
            "",
            "",
            desc,
            "-12.30",
            "",
            "100.00",
            "PLN",
        ),
    )
    (r,) = parse(data).rows
    assert r.number == IBAN.replace(" ", "")
    assert not r.is_card
    assert r.kind is Kind.CARD
    assert r.amount == Decimal("-12.30")
    assert r.balance_after == Decimal("100.00")
    assert r.description == "LIDL UL. TESTOWA 5 TESTOWO POL 2026-09-29"


def test_transfer_row_counterparty() -> None:
    data = make(
        row(
            IBAN,
            "2026-09-01",
            "2026-09-01",
            "PRZELEW PRZYCHODZĄCY",
            "11 2222 3333 4444 5555 6666 7777",
            "FIRMA\xa0UL. TESTOWA 1\xa000-000 TESTOWO",
            "WYNAGRODZENIE",
            "",
            "5000.00",
            "6000.00",
            "PLN",
        ),
    )
    (r,) = parse(data).rows
    assert r.kind is Kind.TRANSFER_IN
    assert r.counterparty_name == "FIRMA"
    assert r.counterparty_account == "PL11222233334444555566667777"


def test_card_row_with_foreign_currency() -> None:
    desc = "SKLEP TESTOWY 001        , TESTOWO 5    , 380 -10.0 EUR"
    data = make(row(CARD, "2026-07-24", "2026-07-26", "", "", "", desc, "-43.21", "", "", "PLN"))
    (r,) = parse(data).rows
    assert r.is_card
    assert r.kind is Kind.CARD
    assert r.tx_date == date(2026, 7, 24)
    assert r.settle_date == date(2026, 7, 26)
    assert r.balance_after is None
    assert r.orig_amount == Decimal("-10.00")
    assert r.orig_currency == "EUR"
    assert r.description == "SKLEP TESTOWY 001 TESTOWO 5"


def test_collapse_keeps_real_twins() -> None:
    desc = "SKLEP , TESTOWO , 616"
    twin = row(CARD, "2026-07-01", "2026-07-02", "", "", "", desc, "-5.00", "", "", "PLN")
    other = twin.replace("1234 XXXX XXXX 5678", "9999 XXXX XXXX 0000")
    # karta główna: dwa identyczne zakupy; dodatkowa: tylko jeden z nich
    rows = parse(make(twin, twin, other)).rows
    by_number: dict[str, list[csv_import.CsvRow]] = {}
    for r in rows:
        by_number.setdefault(r.number, []).append(r)
    collapsed = collapse(by_number)
    assert [r.occurrence for r in collapsed] == [0, 1]


def test_balance_break_detected() -> None:
    data = make(
        row(IBAN, "2026-09-02", "2026-09-02", "PROWIZJA", "", "", "X", "-1.00", "", "98.00", "PLN"),
        row(
            IBAN, "2026-09-01", "2026-09-01", "PROWIZJA", "", "", "Y", "-1.00", "", "100.00", "PLN"
        ),
    )
    assert csv_import.balance_breaks(parse(data).rows) == [(2, Decimal("1.00"))]


# --- wejście w okno API: faktury przy transakcji (M37) --------------------------------------


def _invoice_id(conn: sqlite3.Connection, number: str) -> int:
    invoice = invoices.Invoice(
        source="tauron",
        number=number,
        issued_on="2026-09-01",
        due_on="2026-09-15",
        amount=Decimal("20.00"),
        due_amount=Decimal("20.00"),
        gross=None,
        status="nieoplacona",
        period_from=None,
        period_to=None,
        pdf=None,
    )
    with ledger.transaction(conn):
        invoices.store(conn, [invoice])
    row = conn.execute("SELECT id FROM invoice WHERE number = ?", (number,)).fetchone()
    return int(row[0])


@pytest.mark.parametrize("successor_has_own", [False, True])
def test_invoice_link_and_rejects_move_to_api_successor(
    conn: sqlite3.Connection,
    accounts: tuple[int, int],
    monkeypatch: pytest.MonkeyPatch,
    successor_has_own: bool,
) -> None:
    cur, _ = accounts
    data = csv_bytes(
        cur_row("2026-09-10", "ZAKUP - FIZ. UŻYCIE KARTY", "ZAKUP X", "-20.00", "80.00"),
        cur_row("2026-09-01", "PRZELEW PRZYCHODZĄCY", "WPŁATA", "100.00", "100.00"),
    )
    ledger.ingest_csv(conn, data)
    old = conn.execute("SELECT id FROM txn WHERE amount = '-20.00'").fetchone()[0]
    linked, rejected, own = (_invoice_id(conn, f"FV/TEST/{n}/26") for n in (1, 2, 3))
    conn.execute("INSERT INTO txn_invoice VALUES (?, ?, 'chosen')", (old, linked))
    conn.execute("INSERT INTO txn_invoice_reject VALUES (?, ?)", (old, rejected))
    with monkeypatch.context() as m:  # najpierw sam wpis z API, przeliczenie CSV niżej
        m.setattr(ledger, "rebuild_derived", lambda conn: None)
        api(conn, cur, [tx("R|1", "2026-09-10", "-20.00", "ZAKUP X")])
    new = conn.execute("SELECT id FROM txn WHERE source = 'eb'").fetchone()[0]
    if successor_has_own:  # następca dostał fakturę, zanim CSV został przeliczony
        conn.execute("INSERT INTO txn_invoice VALUES (?, ?, 'auto')", (new, own))

    with ledger.transaction(conn):
        ledger.rebuild_derived(conn)

    assert conn.execute("SELECT 1 FROM txn WHERE id = ?", (old,)).fetchone() is None
    links = [tuple(r) for r in conn.execute("SELECT * FROM txn_invoice")]
    assert links == [(new, own, "auto") if successor_has_own else (new, linked, "chosen")]
    rejects = [tuple(r) for r in conn.execute("SELECT * FROM txn_invoice_reject")]
    assert rejects == [(new, rejected)]


def test_warranty_and_refunds_move_to_api_successor(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    cur, _ = accounts
    data = csv_bytes(
        cur_row("2026-09-10", "ZAKUP - FIZ. UŻYCIE KARTY", "ZAKUP X", "-20.00", "80.00"),
        cur_row("2026-09-01", "PRZELEW PRZYCHODZĄCY", "WPŁATA", "100.00", "100.00"),
    )
    ledger.ingest_csv(conn, data)
    old = conn.execute("SELECT id FROM txn WHERE amount = '-20.00'").fetchone()[0]
    inflow = conn.execute("SELECT id FROM txn WHERE amount = '100.00'").fetchone()[0]
    conn.execute(
        "INSERT INTO warranty (txn_id, invoice_id, position, item, amount, status) "
        "VALUES (?, ?, -1, 'Rzecz', '20.00', 'active')",
        (old, _invoice_id(conn, "FV/TEST/1/26")),
    )
    for txn_id, matched, status in ((old, None, "open"), (None, old, "matched")):
        conn.execute(
            "INSERT INTO refund_expect (txn_id, matched_txn_id, amount, currency, created_on, "
            "due_on, source, status) VALUES (?, ?, '20.00', 'PLN', '2026-09-11', '2026-09-25', "
            "'manual', ?)",
            (txn_id, matched, status),
        )

    api(conn, cur, [tx("R|1", "2026-09-10", "-20.00", "ZAKUP X")])

    new = conn.execute("SELECT id FROM txn WHERE source = 'eb'").fetchone()[0]
    assert new not in (old, inflow)
    assert [r[0] for r in conn.execute("SELECT txn_id FROM warranty")] == [new]
    rows = conn.execute("SELECT txn_id, matched_txn_id FROM refund_expect ORDER BY id")
    assert [tuple(r) for r in rows] == [(new, None), (None, new)]


def test_card_holder_and_piggy_move_to_api_successor(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    cur, _ = accounts
    data = csv_bytes(
        cur_row("2026-09-10", "ZAKUP - FIZ. UŻYCIE KARTY", "ZAKUP X", "-20.00", "80.00"),
        cur_row("2026-09-01", "PRZELEW PRZYCHODZĄCY", "WPŁATA", "100.00", "100.00"),
    )
    ledger.ingest_csv(conn, data)
    holder = conn.execute(
        "INSERT INTO card_holder (name, created_at) VALUES ('Osoba 1', '2026-09-01')"
    ).lastrowid
    pig = conn.execute(
        "INSERT INTO piggy (name, account_number, created_at) VALUES ('Cel', ?, '2026-09-01')",
        ("9" * 26,),
    ).lastrowid
    conn.execute(
        "UPDATE txn SET card_holder_id = ?, piggy_id = ? WHERE amount = '-20.00'", (holder, pig)
    )

    api(conn, cur, [tx("R|1", "2026-09-10", "-20.00", "ZAKUP X")])

    row = conn.execute("SELECT card_holder_id, piggy_id FROM txn WHERE source = 'eb'").fetchone()
    assert tuple(row) == (holder, pig)
