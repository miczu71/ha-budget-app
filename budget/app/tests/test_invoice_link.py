"""Dopasowanie faktur do płatności, ekran „Faktury” i faktura przy transakcji (M37 E4)."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import AsyncIterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from budget import fx, invoice_link, invoices, ledger
from budget.service import Service
from budget.storage.db import now_iso

from .test_categorize_engine import add, conn
from .test_web import INGRESS, _client, service

__all__ = ["conn", "service"]

NUMBER = "FV/TEST/1001/26"


def inv(
    conn: sqlite3.Connection,
    number: str = NUMBER,
    amount: str = "100.00",
    *,
    source: str = "tauron",
    issued: str | None = "2026-09-01",
    due: str | None = "2026-09-15",
    status: str = "nieoplacona",
    gross: str | None = None,
    pdf: str | None = None,
    seller: str | None = None,
    currency: str = "PLN",
    needs_review: bool = False,
    kind: str = "faktura",
) -> int:
    invoice = invoices.Invoice(
        source=source,
        number=number,
        issued_on=issued,
        due_on=due,
        amount=Decimal(amount),
        due_amount=Decimal(amount),
        gross=Decimal(gross) if gross else None,
        status=status,
        period_from=None,
        period_to=None,
        pdf=pdf,
        seller=seller,
        currency=currency,
        needs_review=needs_review,
        kind=kind,
    )
    with ledger.transaction(conn):
        invoices.store(conn, [invoice])
    row = conn.execute(
        "SELECT id FROM invoice WHERE source = ? AND number = ?", (source, number)
    ).fetchone()
    return int(row[0])


def pay(
    conn: sqlite3.Connection,
    amount: str = "-100.00",
    description: str = "TAURON OPLATA",
    counterparty: str | None = None,
    *,
    day: str = "2026-09-10",
    **extra: object,
) -> int:
    return add(conn, amount, "transfer_out", description, counterparty, day=day, **extra)


def match(conn: sqlite3.Connection) -> invoice_link.MatchResult:
    with ledger.transaction(conn):
        return invoice_link.match(conn)


def pairs(conn: sqlite3.Connection) -> dict[int, int]:
    return {t: linked.invoice_id for t, linked in invoice_link.links(conn).items()}


def status(conn: sqlite3.Connection, txn_id: int) -> str:
    return str(
        conn.execute("SELECT status FROM txn_invoice WHERE txn_id = ?", (txn_id,)).fetchone()[0]
    )


def test_labels() -> None:
    assert invoice_link.label("tauron") == "Tauron"
    assert invoice_link.label("mpwik") == "MPWiK"
    assert invoice_link.label("poczta") == "Z poczty"
    assert "poczta" not in invoice_link.VENDORS
    assert invoice_link.label("inne-zrodlo") == "INNE-ZRODLO"


# --- numer w tytule -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    ["TAURON FV-TEST-1001-26", "TAURON fv test 1001 26", "TAURON za FVTEST100126.", NUMBER],
)
def test_number_links_at_any_amount_and_date(conn: sqlite3.Connection, title: str) -> None:
    invoice = inv(conn, pdf="a.pdf")
    t = pay(conn, "-130.50", title, "TAURON SPRZEDAZ X", day="2026-12-30")
    assert match(conn) == invoice_link.MatchResult(1, 0, 0)
    assert invoice_link.links(conn) == {
        t: invoice_link.Linked(invoice, "tauron", NUMBER, Decimal("100.00"), Decimal("30.50"), True)
    }
    assert status(conn, t) == "auto"


def test_number_in_counterparty_and_negative_diff(conn: sqlite3.Connection) -> None:
    inv(conn)
    t = pay(conn, "-60.00", "przelew", "Tauron FV-TEST-1001-26")
    match(conn)
    linked = invoice_link.links(conn, [t])[t]
    assert linked.diff == Decimal("-40.00") and linked.pdf is False
    assert invoice_link.links(conn, []) == {}


@pytest.mark.parametrize(
    "title",
    ["TAURON FV/TEST/1001/260", "TAURON XFV/TEST/1001/26", "TAURON FV/TEST/1001/2"],
)
def test_number_prefix_does_not_hit(conn: sqlite3.Connection, title: str) -> None:
    inv(conn)
    pay(conn, "-55.00", title)
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)


def test_short_number_is_not_searched(conn: sqlite3.Connection) -> None:
    inv(conn, "A/12/6")
    pay(conn, "-55.00", "TAURON A/12/6")
    assert match(conn).linked == 0


def test_number_needs_vendor_payment(conn: sqlite3.Connection) -> None:
    inv(conn)
    pay(conn, "-100.00", f"SKLEP X {NUMBER}")
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)


def test_number_in_two_payments_is_ambiguous(conn: sqlite3.Connection) -> None:
    inv(conn)
    pay(conn, "-50.00", f"TAURON {NUMBER}", day="2026-09-05")
    pay(conn, "-50.00", f"TAURON {NUMBER}", day="2026-09-06")
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)


def test_payment_with_two_numbers_is_ambiguous(conn: sqlite3.Connection) -> None:
    inv(conn)
    inv(conn, "FV/TEST/1002/26")
    pay(conn, "-100.00", f"TAURON {NUMBER} FV/TEST/1002/26")
    assert match(conn) == invoice_link.MatchResult(0, 2, 0)


def test_amount_pass_skips_payment_naming_an_invoice(conn: sqlite3.Connection) -> None:
    inv(conn, NUMBER, "40.00", status="oplacona")
    first = pay(conn, "-40.00", f"TAURON {NUMBER}")
    match(conn)
    second = inv(conn, "FV/TEST/1002/26", "70.00")
    pay(conn, "-70.00", f"TAURON {NUMBER}", day="2026-09-11")  # numer innej faktury
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert list(pairs(conn)) == [first] and second not in pairs(conn).values()


def test_number_pass_goes_first(conn: sqlite3.Connection) -> None:
    a = inv(conn)
    b = inv(conn, "FV/TEST/1002/26")
    named = pay(conn, "-100.00", f"TAURON {NUMBER}", day="2026-09-09")
    plain = pay(conn, "-100.00", day="2026-09-10")
    assert match(conn) == invoice_link.MatchResult(2, 0, 0)
    assert pairs(conn) == {named: a, plain: b}


# --- kwota ----------------------------------------------------------------------------------


@pytest.mark.parametrize("amount", ["-100.00", "-101.24"])
def test_amount_exact_or_with_fee(conn: sqlite3.Connection, amount: str) -> None:
    invoice = inv(conn)
    t = pay(conn, amount)
    assert match(conn) == invoice_link.MatchResult(1, 0, 0)
    assert pairs(conn) == {t: invoice}


@pytest.mark.parametrize("amount", ["-100.01", "-99.99", "-102.48", "-98.76"])
def test_amount_other_does_not_link(conn: sqlite3.Connection, amount: str) -> None:
    inv(conn)
    pay(conn, amount)
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)


def test_mpwik_has_no_fee(conn: sqlite3.Connection) -> None:
    invoice = inv(conn, source="mpwik")
    pay(conn, "-101.24", "MPWIK OPLATA")
    assert match(conn).linked == 0
    t = pay(conn, "-100.00", "Wodociągi Miasta A", day="2026-09-11")
    assert match(conn).linked == 1
    assert pairs(conn) == {t: invoice}


def test_vendor_payment_only_for_its_vendor(conn: sqlite3.Connection) -> None:
    inv(conn, source="mpwik")
    pay(conn, "-100.00", "TAURON OPLATA")
    assert match(conn).linked == 0


@pytest.mark.parametrize(
    ("day", "due", "linked"),
    [
        ("2026-08-31", "2026-09-15", 0),
        ("2026-09-01", "2026-09-15", 1),
        ("2026-09-18", "2026-09-15", 1),
        ("2026-09-19", "2026-09-15", 0),
        ("2026-09-04", None, 1),
        ("2026-09-05", None, 0),
    ],
)
def test_date_window(conn: sqlite3.Connection, day: str, due: str | None, linked: int) -> None:
    inv(conn, due=due)
    pay(conn, day=day)
    assert match(conn).linked == linked


def test_payment_day_is_transaction_date(conn: sqlite3.Connection) -> None:
    inv(conn)
    pay(conn, day="2026-09-18", booking_date="2026-09-25")
    assert match(conn).linked == 1


def test_no_issue_date_links_only_by_number(conn: sqlite3.Connection) -> None:
    inv(conn, issued=None)
    pay(conn)
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    pay(conn, "-1.00", f"TAURON {NUMBER}")
    assert match(conn).linked == 1


def test_two_payments_stay_unlinked(conn: sqlite3.Connection) -> None:
    inv(conn)
    pay(conn, day="2026-09-05")
    pay(conn, "-101.24", day="2026-09-06")
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)


def test_one_payment_two_invoices_stay_unlinked(conn: sqlite3.Connection) -> None:
    inv(conn)
    inv(conn, "FV/TEST/1002/26")
    pay(conn)
    assert match(conn) == invoice_link.MatchResult(0, 2, 0)


@pytest.mark.parametrize("amount", ["0.00", "-100.00"])
def test_non_positive_invoice_is_skipped(conn: sqlite3.Connection, amount: str) -> None:
    inv(conn, amount=amount)
    t = pay(conn, "-100.00", f"TAURON {NUMBER}")
    assert match(conn) == invoice_link.MatchResult(0, 0, 0)
    assert invoice_link.choices(conn, t) == []


def test_income_own_transfer_and_pending_are_skipped(conn: sqlite3.Connection) -> None:
    inv(conn)
    ids = [
        pay(conn, "100.00", f"TAURON zwrot {NUMBER}"),
        pay(conn, day="2026-09-11", transfer_group="t1"),
        pay(conn, day="2026-09-12", status="PDNG"),
    ]
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert all(invoice_link.choices(conn, t) == [] for t in ids)


def test_unknown_source_is_not_matched(conn: sqlite3.Connection) -> None:
    inv(conn, source="inne")
    t = pay(conn, "-100.00", f"TAURON INNE {NUMBER}")
    assert match(conn) == invoice_link.MatchResult(0, 0, 0)
    assert invoice_link.choices(conn, t) == []


def test_second_match_changes_nothing(conn: sqlite3.Connection) -> None:
    invoice = inv(conn)
    t = pay(conn)
    assert match(conn).linked == 1
    assert match(conn) == invoice_link.MatchResult(0, 0, 0)
    assert pairs(conn) == {t: invoice}


def test_category_is_untouched(conn: sqlite3.Connection) -> None:
    inv(conn)
    pay(conn)
    sql = "SELECT category_id, category_source FROM txn"
    before = [tuple(r) for r in conn.execute(sql)]
    assert match(conn).linked == 1
    assert [tuple(r) for r in conn.execute(sql)] == before


# --- wybór i odłączenie ---------------------------------------------------------------------


def test_choose_and_unlink(conn: sqlite3.Connection) -> None:
    a = inv(conn)
    b = inv(conn, "FV/TEST/1002/26", issued="2026-09-02")
    t = pay(conn)
    other = pay(conn, "-7.00", "SKLEP X")
    assert [c.id for c in invoice_link.choices(conn, t)] == [b, a]  # od najnowszej
    assert invoice_link.choices(conn, other) == []
    with ledger.transaction(conn):
        assert not invoice_link.choose(conn, t, 999)
        assert not invoice_link.choose(conn, other, a)
        assert invoice_link.choose(conn, t, a)
    assert pairs(conn) == {t: a} and status(conn, t) == "chosen"
    assert invoice_link.choices(conn, t) == []
    with ledger.transaction(conn):
        assert not invoice_link.choose(conn, t, b)  # transakcja już połączona
        invoice_link.unlink(conn, t)
        invoice_link.unlink(conn, t)  # drugi raz bez skutku
    assert pairs(conn) == {}
    assert [c.id for c in invoice_link.choices(conn, t)] == [b]
    with ledger.transaction(conn):
        assert not invoice_link.choose(conn, t, a)


def test_choices_by_number(conn: sqlite3.Connection) -> None:
    a = inv(conn)
    t = pay(conn, "-1.00", f"TAURON {NUMBER}", day="2027-01-01")
    assert [c.id for c in invoice_link.choices(conn, t)] == [a]


def test_linked_invoice_is_not_offered(conn: sqlite3.Connection) -> None:
    inv(conn)
    t = pay(conn, day="2026-09-05")
    match(conn)
    twin = pay(conn, day="2026-09-06")
    assert pairs(conn) and t in pairs(conn)
    assert invoice_link.choices(conn, twin) == []


@pytest.mark.parametrize("title", ["TAURON OPLATA", f"TAURON {NUMBER}"])
def test_rejected_pair_does_not_return(conn: sqlite3.Connection, title: str) -> None:
    invoice = inv(conn)
    t = pay(conn, description=title)
    match(conn)
    with ledger.transaction(conn):
        invoice_link.unlink(conn, t)
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert invoice_link.choices(conn, t) == []
    twin = pay(conn, description=title, day="2026-09-11")
    assert match(conn).linked == 1
    assert pairs(conn) == {twin: invoice}


def test_delete_cascades(conn: sqlite3.Connection) -> None:
    inv(conn)
    t = pay(conn)
    match(conn)
    conn.execute("DELETE FROM txn WHERE id = ?", (t,))
    assert conn.execute("SELECT count(*) FROM txn_invoice").fetchone()[0] == 0


# --- usługa ---------------------------------------------------------------------------------


def _account(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO account (id, kind, currency, display_name, created_at) "
        "VALUES (1, 'current', 'PLN', 'Rachunek', ?)",
        (now_iso(),),
    )


def _write(service: Service, **over: Any) -> None:
    item: dict[str, Any] = {
        "numer": NUMBER,
        "data_wystawienia": "2026-09-01",
        "termin_platnosci": "2026-09-15",
        "kwota": "100.00",
        "do_zaplaty": "100.00",
        "status": "nieoplacona",
    }
    item.update(over)
    directory = service.settings.invoices_dir / "tauron"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "faktury.json").write_text(json.dumps({"faktury": [item]}), encoding="utf-8")


def test_service_links_after_import(service: Service, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="budget.service")
    _account(service.conn)
    t = pay(service.conn, "-101.24")
    _write(service)
    assert service.load_invoices() == invoices.StoreResult(added=1, updated=0)
    assert list(pairs(service.conn)) == [t]
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "1 połączonych" in text and "FV/TEST" not in text and "101" not in text


def test_service_match_error_keeps_import(
    service: Service, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _account(service.conn)
    t = pay(service.conn)
    _write(service)

    def boom(conn: sqlite3.Connection) -> None:
        invoice_link.choose(conn, t, 1)
        raise RuntimeError("test")

    monkeypatch.setattr(invoice_link, "match", boom)
    assert service.load_invoices() == invoices.StoreResult(added=1, updated=0)
    assert service.conn.execute("SELECT count(*) FROM invoice").fetchone()[0] == 1
    assert pairs(service.conn) == {}  # transakcja dopasowania wycofana
    assert logging.ERROR in [r.levelno for r in caplog.records]


# --- panel ----------------------------------------------------------------------------------


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    _account(service.conn)
    async with _client(service) as c:
        yield c


def _results(page: str) -> str:
    return page.split('id="inv-results"', 1)[1].split("</section>", 1)[0]


async def test_screen_empty(client: httpx.AsyncClient) -> None:
    r = await client.get("/faktury")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert "Brak faktur." in r.text and f'href="{INGRESS}/faktury"' in r.text


async def test_screen_list_and_filters(client: httpx.AsyncClient, service: Service) -> None:
    conn = service.conn
    paid = inv(conn, NUMBER, "100.00", status="oplacona", pdf="a.pdf", gross="130.00")
    inv(conn, "FV/TEST/1002/26", "55.00", source="mpwik", issued="2026-08-01", due="2026-08-15")
    inv(conn, "FV/TEST/1003/26", "66.00", source="inne", issued="2099-01-01", due="2099-01-15")
    pay(conn, "-101.24")
    match(conn)

    page = (await client.get("/faktury")).text
    rows = _results(page)
    order = [rows.index(n) for n in ("FV/TEST/1003/26", NUMBER, "FV/TEST/1002/26")]
    assert order == sorted(order)
    assert "Tauron" in rows and "MPWiK" in rows and "INNE" in rows
    assert "opłacona" in rows and "brutto 130,00" in rows
    assert rows.count("nieopłacona po terminie") == 1 and 'class="neg"' in rows
    assert f'href="{INGRESS}/faktury/{paid}/pdf" target="_blank" rel="noopener"' in rows
    assert rows.count(">PDF</a>") == 1
    assert f'href="{INGRESS}/transactions?date_from=2026-09-10&amp;date_to=2026-09-10"' in rows
    assert "101,24" in rows and "różnica +1,24" in rows

    only = _results((await client.get("/faktury?source=mpwik")).text)
    assert "FV/TEST/1002/26" in only and NUMBER not in only
    only = _results((await client.get("/faktury?status=oplacona&source=")).text)
    assert NUMBER in only and "FV/TEST/1002/26" not in only
    junk = _results((await client.get("/faktury?source=zzz&status=zzz")).text)
    assert NUMBER in junk and "FV/TEST/1002/26" in junk
    none = _results((await client.get("/faktury?source=mpwik&status=oplacona")).text)
    assert "Żadna faktura nie pasuje do filtrów." in none


async def test_transactions_link_choice_and_unlink(
    client: httpx.AsyncClient, service: Service
) -> None:
    conn = service.conn
    a = inv(conn, pdf="a.pdf")
    b = inv(conn, "FV/TEST/1002/26")
    t = pay(conn, "-101.24")
    url = f"/transactions/{t}/invoice"

    editor = (await client.get(f"/transactions/{t}/category")).text
    assert "Pasująca faktura" in editor and f'{{"invoice_id": {a}}}' in editor
    assert f'hx-post="{INGRESS}{url}"' in editor and f'{{"invoice_id": {b}}}' in editor

    r = await client.post(url, data={"invoice_id": "abc"})
    assert "nie można już wybrać" in r.text and pairs(conn) == {}
    r = await client.post(url, data={"invoice_id": str(a)})
    assert pairs(conn) == {t: a}
    assert f'href="{INGRESS}/faktury/{a}/pdf" target="_blank"' in r.text
    assert ">faktura</a>" in r.text and "różnica +1,24" in r.text and "to nie ta faktura" in r.text
    page = (await client.get("/transactions")).text
    assert ">faktura</a>" in page and "różnica +1,24" in page and "to nie ta faktura" in page
    again = (await client.get(f"/transactions/{t}/category")).text
    assert "Pasująca faktura" not in again
    cancel = (await client.get(f"/transactions/{t}/category?cancel=1")).text
    assert ">faktura</a>" in cancel

    r = await client.post(url, data={"action": "unlink"})
    assert ">faktura</a>" not in r.text and pairs(conn) == {}
    editor = (await client.get(f"/transactions/{t}/category")).text
    assert f'{{"invoice_id": {a}}}' not in editor and f'{{"invoice_id": {b}}}' in editor
    assert (await client.post("/transactions/999/invoice", data={})).status_code == 404


async def test_transactions_link_without_pdf_or_diff(
    client: httpx.AsyncClient, service: Service
) -> None:
    inv(service.conn)
    pay(service.conn)
    match(service.conn)
    page = (await client.get("/transactions")).text
    cell = page.split('class="cat"', 1)[1].split("</td>", 1)[0]
    assert f'href="{INGRESS}/faktury">faktura</a>' in cell and "różnica" not in cell


def test_invoice_ambiguous_by_number_is_not_linked_by_amount(conn: sqlite3.Connection) -> None:
    inv(conn)
    pay(conn, "-60.00", f"TAURON {NUMBER}")
    pay(conn, "-40.00", f"TAURON {NUMBER}")
    pay(conn, "-100.00")
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)
    assert pairs(conn) == {}


# --- co jest do zapłaty (unpaid, „po terminie”) ---------------------------------------------


@pytest.mark.parametrize(
    ("status_", "paid", "open_"),
    [
        ("czesciowo", "-40.00", True),
        ("czesciowo", "-100.00", False),
        ("czesciowo", "-101.24", False),
        ("nieoplacona", "-40.00", False),
    ],
)
def test_unpaid_linked_partial(
    conn: sqlite3.Connection, status_: str, paid: str, open_: bool
) -> None:
    invoice = inv(conn, status=status_)
    conn.execute("UPDATE invoice SET due_amount = '60.00'")
    t = pay(conn, paid, f"TAURON {NUMBER}")
    match(conn)
    assert pairs(conn) == {t: invoice}
    expected = [(invoice, Decimal("60.00"))] if open_ else []
    assert [(b.invoice_id, b.amount) for b in invoice_link.unpaid(conn)] == expected


def test_unpaid_linked_partial_without_due_amount(conn: sqlite3.Connection) -> None:
    inv(conn, status="czesciowo")
    conn.execute("UPDATE invoice SET due_amount = '0.00'")
    pay(conn, "-40.00", f"TAURON {NUMBER}")
    assert match(conn).linked == 1
    assert invoice_link.unpaid(conn) == []


@pytest.mark.parametrize(("currency", "open_"), [("PLN", True), ("EUR", False), ("", False)])
def test_unpaid_only_pln(conn: sqlite3.Connection, currency: str, open_: bool) -> None:
    invoice = inv(conn, currency=currency)
    assert [b.invoice_id for b in invoice_link.unpaid(conn)] == ([invoice] if open_ else [])


def _mail_row(page: str) -> str:
    return _results(page).split("<tbody>", 1)[1].split("</tr>", 1)[0]


def _cell(row: str, name: str) -> str:
    return row.split(f"inv-{name}", 1)[1].split("</td>", 1)[0]


async def test_screen_foreign_currency_seller_and_review(
    client: httpx.AsyncClient, service: Service
) -> None:
    invoice = inv(service.conn, source="poczta", amount="100.00", gross="130.00", status="oplacona")
    service.conn.execute(
        "UPDATE invoice SET currency = 'EUR', seller = 'Sklep X', needs_review = 1"
    )
    t = pay(service.conn, "-430.00", "SKLEP X")
    service.conn.execute("INSERT INTO txn_invoice VALUES (?, ?, 'chosen')", (t, invoice))
    page = (await client.get("/faktury")).text
    assert ">Z poczty</option>" in page
    row = _mail_row(page)
    assert "Sklep X" in _cell(row, "vendor") and "Z poczty" not in row
    amount = _cell(row, "amount")
    assert "100,00\xa0€" in amount and "brutto 130,00\xa0€" in amount and "zł" not in amount
    payment = _cell(row, "payment")
    assert "430,00\xa0zł" in payment and "różnica" not in payment
    assert '<br><span class="muted small">do sprawdzenia</span>' in _cell(row, "status")


@pytest.mark.parametrize("currency", ["", "USD"])
async def test_screen_other_currency_is_not_zloty(
    client: httpx.AsyncClient, service: Service, currency: str
) -> None:
    inv(service.conn, source="poczta")
    service.conn.execute("UPDATE invoice SET currency = ?", (currency,))
    row = _mail_row((await client.get("/faktury")).text)
    assert "100,00" in _cell(row, "amount") and "zł" not in _cell(row, "amount")
    assert "po terminie" not in row


async def test_screen_without_seller_shows_source(
    client: httpx.AsyncClient, service: Service
) -> None:
    inv(service.conn, source="poczta")
    row = _mail_row((await client.get("/faktury")).text)
    assert "Z poczty" in _cell(row, "vendor")
    assert "100,00\xa0zł" in _cell(row, "amount") and "do sprawdzenia" not in row


@pytest.mark.parametrize(
    ("status_", "due_amount", "linked", "overdue"),
    [
        ("nieoplacona", "100.00", False, True),
        ("nieoplacona", "100.00", True, False),
        ("nieoplacona", "0.00", False, False),
        ("czesciowo", "60.00", False, True),
        ("czesciowo", "60.00", True, True),
        ("oplacona", "0.00", False, False),
    ],
)
async def test_screen_overdue_follows_unpaid(
    client: httpx.AsyncClient,
    service: Service,
    status_: str,
    due_amount: str,
    linked: bool,
    overdue: bool,
) -> None:
    inv(service.conn, status=status_, due="2026-09-15")
    service.conn.execute("UPDATE invoice SET due_amount = ?", (due_amount,))
    if linked:
        pay(service.conn, "-40.00", f"TAURON {NUMBER}")
        assert match(service.conn).linked == 1
    rows = _results((await client.get("/faktury")).text)
    assert ("po terminie" in rows) is overdue
    assert ('class="neg"' in rows) is overdue
    if overdue and status_ == "czesciowo":
        assert "częściowo opłacona po terminie" in rows


@pytest.mark.parametrize(("offset", "overdue"), [(-1, True), (0, False)])
async def test_screen_overdue_needs_past_due(
    client: httpx.AsyncClient, service: Service, offset: int, overdue: bool
) -> None:
    due_on = service.now().date() + timedelta(days=offset)
    inv(service.conn, due=due_on.isoformat())
    assert ("po terminie" in _results((await client.get("/faktury")).text)) is overdue


# --- faktury z poczty (M38 E3) ---------------------------------------------------------------

SELLER = "Testex Sp. z o.o."


def mail(
    conn: sqlite3.Connection,
    number: str = NUMBER,
    amount: str = "100.00",
    *,
    seller: str | None = SELLER,
    issued: str | None = "2026-09-01",
    due: str | None = "2026-09-15",
    status: str = "oplacona",
    currency: str = "PLN",
    needs_review: bool = False,
) -> int:
    return inv(
        conn,
        number,
        amount,
        source="poczta",
        issued=issued,
        due=due,
        status=status,
        seller=seller,
        currency=currency,
        needs_review=needs_review,
    )


def buy(
    conn: sqlite3.Connection,
    amount: str = "-100.00",
    description: str = "TESTEX ZAKUP",
    counterparty: str | None = None,
    *,
    day: str = "2026-09-10",
    **extra: object,
) -> int:
    return pay(conn, amount, description, counterparty, day=day, **extra)


def offered(conn: sqlite3.Connection, txn_id: int) -> list[int]:
    return [c.id for c in invoice_link.choices(conn, txn_id)]


@pytest.mark.parametrize(
    ("seller", "patterns"),
    [
        (None, ()),
        ("", ()),
        ("Testex", ("TESTEX",)),
        ("Żółć-Test Spółka z o.o.", ("ZOLC-TEST", "ZOLCTEST")),
        ("X-KOM sp. z o.o.", ("X-KOM", "XKOM")),
        ("A-BC SA", ()),
        ("Abc Ab 12", ()),
        ("Testex Testex", ("TESTEX",)),
        ("Sklep Online Polska Spółka Akcyjna", ()),
        (
            "SPOL POLAND JAWNA CYWILNA LIMITED GMBH SKLEPY SHOP STORE FIRMA "
            "PRZEDSIEBIORSTWO HANDLOWE HANDLOWO USLUGOWE USLUGOWY USLUGI GRUPA GROUP CENTRUM "
            "CENTER INTERNATIONAL EUROPE SERVICE SERVICES COMPANY HOLDING",
            (),
        ),
    ],
)
def test_seller_patterns(seller: str | None, patterns: tuple[str, ...]) -> None:
    assert invoice_link.seller_patterns(seller) == patterns


@pytest.mark.parametrize("stem", ["ODPOWIEDZ", "OGRANICZ", "KOMANDYT"])
def test_seller_legal_form_stems_are_generic(stem: str) -> None:
    assert invoice_link.seller_patterns(f"Testex {stem}XYZ {stem}") == ("TESTEX",)
    assert invoice_link.seller_patterns(f"Testex X{stem}") == ("TESTEX", f"X{stem}")


def test_seller_aliases() -> None:
    assert invoice_link.seller_patterns("TERG SA") == ("TERG", "MEDIA EXPERT", "MEDIAEXPERT")
    assert invoice_link.seller_patterns("Euronet sp. z o.o.") == (
        "EURONET",
        "RTV EURO",
        "EURO RTV",
    )
    assert invoice_link.seller_patterns("Martins SA") == ("MARTINS", "BIEDRONKA")


def test_alias_links(conn: sqlite3.Connection) -> None:
    invoice = mail(conn, seller="TERG SA")
    t = buy(conn, description="MEDIAEXPERT 12 MIASTO A")
    assert match(conn).linked == 1
    assert pairs(conn) == {t: invoice}


@pytest.mark.parametrize(
    ("description", "counterparty", "merchant"),
    [
        ("zakup TESTEX 12", None, None),
        ("przelew", "Testex Sp. z o.o.", None),
        ("przelew", None, "Testex"),
        ("BRAMKA*TESTEXPOL", None, None),
    ],
)
def test_mail_links_by_amount(
    conn: sqlite3.Connection, description: str, counterparty: str | None, merchant: str | None
) -> None:
    invoice = mail(conn)
    t = buy(conn, "-100.00", description, counterparty, merchant=merchant)
    assert match(conn) == invoice_link.MatchResult(1, 0, 0)
    assert pairs(conn) == {t: invoice} and status(conn, t) == "auto"


@pytest.mark.parametrize("amount", ["-100.01", "-99.99", "-101.24"])
def test_mail_amount_must_be_exact(conn: sqlite3.Connection, amount: str) -> None:
    invoice = mail(conn)
    t = buy(conn, amount)
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert offered(conn, t) == [invoice]  # ręcznie po sprzedawcy


@pytest.mark.parametrize(
    ("day", "issued", "due", "linked"),
    [
        ("2026-08-24", "2026-09-01", "2026-09-15", 0),
        ("2026-08-25", "2026-09-01", "2026-09-15", 1),
        ("2026-09-18", "2026-09-01", "2026-09-15", 1),
        ("2026-09-19", "2026-09-01", "2026-09-15", 0),
        ("2026-09-04", "2026-09-01", None, 1),
        ("2026-09-05", "2026-09-01", None, 0),
        ("2026-09-04", "2026-09-01", "2026-08-20", 1),  # termin przed wystawieniem
        ("2026-09-05", "2026-09-01", "2026-08-20", 0),
        ("2026-09-10", None, "2026-09-15", 0),
    ],
)
def test_mail_date_window(
    conn: sqlite3.Connection, day: str, issued: str | None, due: str | None, linked: int
) -> None:
    invoice = mail(conn, issued=issued, due=due)
    t = buy(conn, day=day)
    assert match(conn).linked == linked
    if not linked:
        assert offered(conn, t) == ([invoice] if issued else [])


def test_mail_without_issue_date_links_by_number(conn: sqlite3.Connection) -> None:
    invoice = mail(conn, issued=None)
    t = buy(conn, "-1.00", f"TESTEX {NUMBER}")
    assert match(conn).linked == 1
    assert pairs(conn) == {t: invoice}


@pytest.mark.parametrize("description", ["SUPERTESTEX", "4TESTEX", "TES TEX", "SKLEP X"])
def test_mail_pattern_must_start_a_word(conn: sqlite3.Connection, description: str) -> None:
    invoice = mail(conn)
    t = buy(conn, description=description)
    named = buy(conn, "-1.00", f"{description} {NUMBER}")
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert offered(conn, t) == [invoice]  # ręcznie po samej kwocie
    assert offered(conn, named) == []  # numer liczy się tylko u sprzedawcy


@pytest.mark.parametrize("description", ["XKOM MIASTO A", "x-kom.pl"])
def test_mail_hyphenated_seller(conn: sqlite3.Connection, description: str) -> None:
    mail(conn, seller="X-KOM sp. z o.o.")
    buy(conn, "-100.00", "KOM X", day="2026-09-11")
    t = buy(conn, description=description)
    assert match(conn).linked == 1
    assert list(pairs(conn)) == [t]


@pytest.mark.parametrize("seller", [None, "Sklep Online Polska", "AB SA"])
def test_mail_without_patterns_is_skipped(conn: sqlite3.Connection, seller: str | None) -> None:
    invoice = mail(conn, seller=seller)
    t = buy(conn, description="SKLEP ONLINE POLSKA AB")
    named = buy(conn, "-1.00", f"SKLEP ONLINE POLSKA AB za {NUMBER}")
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert offered(conn, t) == [invoice] and offered(conn, named) == []


def _visits(conn: sqlite3.Connection, payees: list[str | None], column: str) -> None:
    for n, payee in enumerate(payees):
        extra: dict[str, Any] = {column: payee}
        pay(conn, f"-{n + 1}.11", "SKLEP X MIASTOWO", **extra)


@pytest.mark.parametrize("column", ["merchant", "counterparty_name"])
@pytest.mark.parametrize(
    ("payees", "linked"),
    [
        ([f"Punkt {n}" for n in range(11)], 0),  # ponad 10 różnych odbiorców: pospolity
        ([f"Punkt {n}" for n in range(10)], 1),
        (["Punkt A"] * 200, 1),  # częsty sklep: jeden odbiorca
        ([f"Punkt {n}" for n in range(10)] + [None, "", "  "] * 20, 1),  # bez odbiorcy
        ([f"Punkt {n}" for n in range(9)] + ["Żabcia", "ZABCIA", "zabcia "], 1),  # po `fold`
    ],
)
def test_mail_common_pattern_by_distinct_payees(
    conn: sqlite3.Connection, column: str, payees: list[str | None], linked: int
) -> None:
    invoice = mail(conn, seller="Miastowo")
    t = buy(conn, description="SKLEP X MIASTOWO")
    _visits(conn, payees, column)
    assert match(conn).linked == linked
    assert pairs(conn) == ({t: invoice} if linked else {})


def test_mail_payee_is_merchant_before_counterparty(conn: sqlite3.Connection) -> None:
    mail(conn, seller="Miastowo")
    buy(conn, description="SKLEP X MIASTOWO")
    for n in range(30):
        buy(conn, f"-{n + 1}.11", "SKLEP X MIASTOWO", f"Konto {n}", merchant="Punkt A")
    assert match(conn).linked == 1


def test_mail_common_pattern_leaves_other_patterns(conn: sqlite3.Connection) -> None:
    invoice = mail(conn, seller="Testex Miastowo")
    t = buy(conn)
    for n in range(30):
        buy(conn, f"-{n + 1}.11", "SKLEP X MIASTOWO", merchant=f"Punkt {n}")
    assert match(conn).linked == 1
    assert pairs(conn) == {t: invoice}


def test_mail_two_payments_are_left_to_user(conn: sqlite3.Connection) -> None:
    invoice = mail(conn)
    first = buy(conn, day="2026-09-05")
    second = buy(conn, day="2026-09-06")
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)
    assert offered(conn, first) == [invoice] and offered(conn, second) == [invoice]


def test_mail_two_invoices_are_left_to_user(conn: sqlite3.Connection) -> None:
    a = mail(conn)
    b = mail(conn, "FV/TEST/1002/26", issued="2026-09-02")
    t = buy(conn)
    assert match(conn) == invoice_link.MatchResult(0, 2, 0)
    assert offered(conn, t) == [b, a]
    with ledger.transaction(conn):
        assert invoice_link.choose(conn, t, a)
    assert pairs(conn) == {t: a} and status(conn, t) == "chosen"


def test_mail_needs_review_only_by_hand(conn: sqlite3.Connection) -> None:
    invoice = mail(conn, needs_review=True)
    t = buy(conn)
    named = buy(conn, "-1.00", f"TESTEX {NUMBER}")
    assert match(conn) == invoice_link.MatchResult(0, 0, 0)
    assert offered(conn, t) == [invoice] and offered(conn, named) == [invoice]
    assert invoice_link.choices(conn, t)[0].needs_review is True
    with ledger.transaction(conn):
        assert invoice_link.choose(conn, t, invoice)
    assert pairs(conn) == {t: invoice}


def test_mail_unknown_currency_never(conn: sqlite3.Connection) -> None:
    invoice = mail(conn, currency="")
    t = buy(conn)
    named = buy(conn, "-100.00", f"TESTEX {NUMBER}", day="2026-09-11")
    assert match(conn) == invoice_link.MatchResult(0, 0, 0)
    assert offered(conn, t) == [] and offered(conn, named) == []
    with ledger.transaction(conn):
        assert not invoice_link.choose(conn, named, invoice)


@pytest.mark.parametrize("amount", ["0.00", "-100.00"])
def test_mail_non_positive_is_skipped(conn: sqlite3.Connection, amount: str) -> None:
    mail(conn, amount=amount)
    t = buy(conn, "-100.00", f"TESTEX {NUMBER}")
    assert match(conn) == invoice_link.MatchResult(0, 0, 0)
    assert offered(conn, t) == []


def test_mail_number_links_at_any_amount_and_date(conn: sqlite3.Connection) -> None:
    invoice = mail(conn)
    t = buy(conn, "-130.00", "TESTEX fv-test-1001-26", day="2026-12-30")
    plain = buy(conn)  # faktura z numerem w tytułach: po kwocie się nie łączy
    assert match(conn) == invoice_link.MatchResult(1, 0, 0)
    assert pairs(conn) == {t: invoice} and plain not in pairs(conn)


def test_mail_number_without_seller_needs_amount(conn: sqlite3.Connection) -> None:
    mail(conn)
    buy(conn, "-99.00", f"SKLEP X {NUMBER}")  # bez sprzedawcy liczy się też kwota
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)


def test_mail_payment_naming_any_invoice_not_by_amount(conn: sqlite3.Connection) -> None:
    mail(conn)
    mail(conn, "FV/TEST/9999/26", "7.00", seller="Inny Dostawca", needs_review=True)
    t = buy(conn, description="TESTEX FV/TEST/9999/26")
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert pairs(conn) == {} and len(offered(conn, t)) == 1


def test_mail_ambiguous_by_number_is_not_linked_by_amount(conn: sqlite3.Connection) -> None:
    mail(conn)
    buy(conn, "-60.00", f"TESTEX {NUMBER}")
    buy(conn, "-40.00", f"TESTEX {NUMBER}")
    buy(conn)
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)


@pytest.mark.parametrize("seller", ["Test'ex 100% ;DROP TABLE txn; --", "Testex'); -- %"])
def test_mail_seller_with_sql_characters(conn: sqlite3.Connection, seller: str) -> None:
    invoice = mail(conn, seller=seller)
    other = buy(conn, "-100.00", "SKLEP X", day="2026-09-11")
    t = buy(conn, description=seller)
    assert match(conn).linked == 1
    assert pairs(conn) == {t: invoice}
    assert offered(conn, other) == []
    assert conn.execute("SELECT count(*) FROM txn").fetchone()[0] == 2


@pytest.mark.parametrize("title", ["TESTEX ZAKUP", f"TESTEX {NUMBER}"])
def test_mail_unlinked_pair_does_not_return(conn: sqlite3.Connection, title: str) -> None:
    mail(conn)
    t = buy(conn, description=title)
    assert match(conn).linked == 1
    with ledger.transaction(conn):
        invoice_link.unlink(conn, t)
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert offered(conn, t) == []


def test_mail_income_own_transfer_pending_and_linked(conn: sqlite3.Connection) -> None:
    mail(conn)
    ids = [
        buy(conn, "100.00", f"TESTEX zwrot {NUMBER}"),
        buy(conn, day="2026-09-11", transfer_group="t1"),
        buy(conn, day="2026-09-12", status="PDNG"),
    ]
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert all(offered(conn, t) == [] for t in ids)
    t = buy(conn)
    assert match(conn).linked == 1
    mail(conn, "FV/TEST/1002/26")
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert offered(conn, t) == []


def test_mail_is_not_unpaid(conn: sqlite3.Connection) -> None:
    mail(conn, status="nieoplacona")
    mail(conn, "FV/TEST/1002/26", status="czesciowo")
    media = inv(conn)
    assert [b.invoice_id for b in invoice_link.unpaid(conn)] == [media]


def test_mail_and_media_do_not_disturb(conn: sqlite3.Connection) -> None:
    media = inv(conn)
    shop = mail(conn, "FV/TEST/2001/26")
    a = pay(conn)
    b = buy(conn)
    assert match(conn) == invoice_link.MatchResult(2, 0, 0)
    assert pairs(conn) == {a: media, b: shop}


def test_payment_fitting_media_and_mail_is_ambiguous(conn: sqlite3.Connection) -> None:
    media = inv(conn)
    shop = mail(conn, "FV/TEST/2001/26")
    t = pay(conn, description="TAURON przez TESTEX")
    assert match(conn) == invoice_link.MatchResult(0, 2, 0)
    assert sorted(offered(conn, t)) == sorted([media, shop])


def test_choice_label(conn: sqlite3.Connection) -> None:
    media = inv(conn, seller="Tauron Obsługa Testowa")
    shop = mail(conn, "FV/TEST/2001/26")
    t = pay(conn, description="TAURON przez TESTEX")
    labels = {c.id: c.label for c in invoice_link.choices(conn, t)}
    assert labels == {media: "Tauron", shop: SELLER}


def test_match_reads_expenses_once(conn: sqlite3.Connection) -> None:
    for n in range(5):
        mail(conn, f"FV/TEST/30{n:02}/26", f"{n + 1}0.00", seller=f"Dostawca{n}")
        buy(conn, f"-{n + 1}0.00", f"DOSTAWCA{n}")
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    assert match(conn).linked == 5
    conn.set_trace_callback(None)
    assert len([q for q in seen if q.startswith("SELECT") and "FROM txn WHERE" in q]) == 1


async def test_transactions_mail_choice_chip(client: httpx.AsyncClient, service: Service) -> None:
    long = "Testex " + "Bardzo Rozwlekla Nazwa " * 4 + "KONIEC"
    a = mail(service.conn, seller=long, needs_review=True)
    mail(service.conn, "FV/TEST/1002/26", seller="Testex Dwa")
    t = buy(service.conn)
    editor = (await client.get(f"/transactions/{t}/category")).text
    chips = {
        chip.split("}'", 1)[0]: chip.split(">", 1)[1]
        for chip in (
            part.split("</button>", 1)[0] for part in editor.split('hx-vals=\'{"invoice_id": ')[1:]
        )
    }
    review, clean = chips[str(a)], next(v for k, v in chips.items() if k != str(a))
    assert "Testex Bardzo" in review and "…" in review and "KONIEC" not in review
    assert " · do sprawdzenia" in review
    assert "Testex Dwa" in clean and "do sprawdzenia" not in clean
    r = await client.post(f"/transactions/{t}/invoice", data={"invoice_id": str(a)})
    assert ">faktura</a>" in r.text and pairs(service.conn) == {t: a}


@pytest.mark.parametrize("suffix", [" (Testex)", " (Testex (Oddzial A))"])
def test_mail_number_ignores_seller_suffix(conn: sqlite3.Connection, suffix: str) -> None:
    invoice = mail(conn, f"AB/123/26{suffix}")
    t = buy(conn, "-1.00", "TESTEX AB-123-26", day="2026-12-30")
    assert offered(conn, t) == [invoice]
    assert match(conn).linked == 1
    assert pairs(conn) == {t: invoice}


def test_mail_suffixed_number_blocks_amount_pass(conn: sqlite3.Connection) -> None:
    mail(conn)
    mail(conn, "AB/123/26 (Testex)", "7.00", seller="Inny Dostawca")
    buy(conn, description="TESTEX AB/123/26")
    assert match(conn) == invoice_link.MatchResult(0, 0, 2)


def test_media_number_keeps_suffix(conn: sqlite3.Connection) -> None:
    inv(conn, "AB/123/26 (Testex)")
    t = pay(conn, "-1.00", "TAURON AB/123/26", day="2026-12-30")
    assert match(conn).linked == 0
    assert offered(conn, t) == []


@pytest.mark.parametrize("seller", [SELLER, None, "AB SA"])
@pytest.mark.parametrize("review", [False, True])
def test_mail_choice_by_amount_without_seller_name(
    conn: sqlite3.Connection, seller: str | None, review: bool
) -> None:
    invoice = mail(conn, seller=seller, needs_review=review)
    t = buy(conn, description="BRAMKA PLATNOSCI 123")
    assert match(conn).linked == 0
    assert offered(conn, t) == [invoice]
    with ledger.transaction(conn):
        assert invoice_link.choose(conn, t, invoice)
    assert pairs(conn) == {t: invoice} and status(conn, t) == "chosen"
    mail(conn, "FV/TEST/1002/26", seller=seller)
    assert offered(conn, t) == []  # transakcja ma już fakturę
    with ledger.transaction(conn):
        invoice_link.unlink(conn, t)
    assert invoice not in offered(conn, t)


def test_mail_choices_put_named_seller_first(conn: sqlite3.Connection) -> None:
    named = mail(conn, issued="2026-09-01")
    other = mail(conn, "FV/TEST/1002/26", issued="2026-09-05", seller="Inny Dostawca")
    media = inv(conn, "FV/TEST/1003/26", issued="2026-08-30")
    t = buy(conn)
    assert offered(conn, t) == [named, other]  # media tylko u swojego dostawcy
    assert media not in offered(conn, t)


@pytest.mark.parametrize(
    "extra", [{"transfer_group": "t1"}, {"status": "PDNG"}, {"amount": "100.00"}]
)
def test_mail_choice_without_name_needs_expense(
    conn: sqlite3.Connection, extra: dict[str, str]
) -> None:
    mail(conn)
    t = buy(conn, extra.pop("amount", "-100.00"), "BRAMKA", **extra)
    assert offered(conn, t) == []
    assert offered(conn, 999) == []


# --- przegląd przed wydaniem M38 ------------------------------------------------------------


@pytest.mark.parametrize("number", ["12/2026", "2026/12", "05/12/2026", "2026-12-05"])
def test_mail_date_like_number_never_matches(conn: sqlite3.Connection, number: str) -> None:
    inv(conn, number, "500.00", source="poczta", seller="Testex")
    pay(conn, "-30.00", "TESTEX 05.12.2026 2026-12-05", day="2026-12-05")

    match(conn)

    assert pairs(conn) == {}


def test_foreign_expense_never_matches_mail_invoice(conn: sqlite3.Connection) -> None:
    inv(conn, source="poczta", seller="Testex")
    txn = pay(conn, description="TESTEX")
    conn.execute("UPDATE txn SET currency = 'EUR' WHERE id = ?", (txn,))

    match(conn)

    assert pairs(conn) == {}
    assert invoice_link.choices(conn, txn) == []


def test_unbalanced_suffix_is_stripped(conn: sqlite3.Connection) -> None:
    invoice = inv(conn, "AB/123456 (Testex (dawniej Te)", source="poczta", seller="Testex")
    txn = pay(conn, "-1.00", "TESTEX AB/123456")

    match(conn)

    assert pairs(conn) == {txn: invoice}


def test_no_difference_after_currency_change(conn: sqlite3.Connection) -> None:
    invoice = inv(conn, source="poczta", seller="Testex")
    txn = pay(conn, description="TESTEX")
    match(conn)
    conn.execute("UPDATE invoice SET currency = 'EUR', amount = '20.00' WHERE id = ?", (invoice,))

    assert invoice_link.links(conn)[txn].diff == 0


# --- wybór ręczny: inna kwota, waluta, spóźnienie -------------------------------------------


@pytest.mark.parametrize("currency", ["EUR", "USD"])
def test_foreign_invoice_is_chosen_only_by_hand(conn: sqlite3.Connection, currency: str) -> None:
    invoice = mail(conn, currency=currency)
    t = buy(conn, "-100.00")  # ta sama liczba w złotych to nie ta sama kwota
    other = buy(conn, "-100.00", "SKLEP X")
    named = buy(conn, "-100.00", f"TESTEX {NUMBER}", day="2026-09-11")
    assert match(conn).linked == 0
    assert offered(conn, t) == offered(conn, named) == [invoice]
    assert offered(conn, other) == []
    with ledger.transaction(conn):
        assert invoice_link.choose(conn, t, invoice)
    assert pairs(conn) == {t: invoice}


@pytest.mark.parametrize(
    ("day", "amount", "shown"),
    [
        ("2026-09-25", "-100.00", True),  # po terminie
        ("2026-09-10", "-71.00", True),  # inna kwota
        ("2026-10-16", "-71.00", True),
        ("2026-10-17", "-71.00", False),
        ("2026-07-18", "-71.00", True),
        ("2026-07-17", "-71.00", False),
    ],
)
def test_vendor_payment_near_issue_is_offered(
    conn: sqlite3.Connection, day: str, amount: str, shown: bool
) -> None:
    invoice = inv(conn)
    t = pay(conn, amount, day=day)
    assert match(conn).linked == 0
    assert offered(conn, t) == ([invoice] if shown else [])


def test_near_choices_follow_exact_ones_by_distance_with_limit(conn: sqlite3.Connection) -> None:
    ids = [
        inv(conn, f"FV/TEST/20{n:02}/26", "5.00", issued=f"2026-08-{n:02}") for n in range(1, 11)
    ]
    exact = inv(conn, "FV/TEST/3001/26", issued="2026-09-01")
    t = pay(conn)
    assert offered(conn, t) == [exact, *reversed(ids)][: 1 + invoice_link.MAX_BY_NAME]


def test_rejected_pair_is_not_offered_near(conn: sqlite3.Connection) -> None:
    invoice = inv(conn)
    t = pay(conn, "-71.00")
    with ledger.transaction(conn):
        assert invoice_link.choose(conn, t, invoice)
        invoice_link.unlink(conn, t)
    assert offered(conn, t) == []


def test_short_seller_alias(conn: sqlite3.Connection) -> None:
    assert invoice_link.seller_patterns("P4 AB") == ("PLAY",)
    invoice = mail(conn, seller="P4 AB")
    t = buy(conn, "-101.99", "PLAY FAKTURA")
    assert offered(conn, t) == [invoice]


async def test_card_shows_invoice_currency(client: httpx.AsyncClient, service: Service) -> None:
    mail(service.conn, currency="EUR")
    t = buy(service.conn, "-430.00")
    page = (await client.get(f"/transactions/{t}/category")).text
    chip = page.split("inv-chip", 1)[1].split("</button>", 1)[0]
    assert "100,00\xa0€" in chip and "zł" not in chip


@pytest.mark.parametrize(
    ("description", "hit"),
    [
        ("PLAY FAKTURA", True),
        ("GOOGLE PLAY APPS", False),
        ("GOOGLE*PLAY", False),
        ("PLAYSTATION NETWORK", False),
    ],
)
def test_play_alias_only_the_operator(
    conn: sqlite3.Connection, description: str, hit: bool
) -> None:
    invoice = mail(conn, seller="P4 AB")
    t = buy(conn, description=description)
    assert match(conn).linked == int(hit)
    assert pairs(conn) == ({t: invoice} if hit else {})


def test_near_limit_keeps_the_exact_amount(conn: sqlite3.Connection) -> None:
    exact = inv(conn, "FV/TEST/4001/26", issued="2026-08-01", due="2026-08-15")
    for n in range(10):
        inv(conn, f"FV/TEST/50{n:02}/26", "5.00", issued=f"2026-09-{n + 1:02}")
    t = pay(conn)
    assert offered(conn, t)[0] == exact
    assert len(offered(conn, t)) == invoice_link.MAX_BY_NAME


# --- automat 0.82.0: opłata operatora, alias, waluta obca ------------------------------------


@pytest.mark.parametrize(("amount", "linked"), [("-100.00", 1), ("-101.99", 1), ("-101.24", 0)])
def test_operator_fee(conn: sqlite3.Connection, amount: str, linked: int) -> None:
    mail(conn, seller="P4")
    buy(conn, amount, "PLAY FAKTURA")
    assert match(conn).linked == linked


def test_operator_fee_only_for_operator(conn: sqlite3.Connection) -> None:
    mail(conn, seller="Fun Play Sp. z o.o.")
    buy(conn, "-101.99", "PLAY FAKTURA")
    assert match(conn).linked == 0


def test_operator_fee_two_payments_stay_unlinked(conn: sqlite3.Connection) -> None:
    mail(conn, seller="P4")
    buy(conn, "-100.00", "PLAY FAKTURA")
    buy(conn, "-101.99", "PLAY FAKTURA", day="2026-09-11")
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)


def test_motorway_alias(conn: sqlite3.Connection) -> None:
    assert "ASFINAG" in invoice_link.seller_patterns("Testowe Autobahnen- und Test AG")
    invoice = mail(conn, seller="Autobahnen Test AG")
    t = buy(conn, description="ASFINAG MAUT 123")
    assert match(conn).linked == 1
    assert pairs(conn) == {t: invoice}


def rate(conn: sqlite3.Connection, day: str = "2026-09-09", mid: str = "4.0000") -> None:
    fx.store(conn, "EUR", {date.fromisoformat(day): Decimal(mid)})


@pytest.mark.parametrize(
    ("amount", "linked"),
    [("-395.99", 0), ("-396.00", 1), ("-400.00", 1), ("-416.00", 1), ("-416.01", 0)],
)
def test_foreign_amount_within_rate_range(
    conn: sqlite3.Connection, amount: str, linked: int
) -> None:
    invoice = mail(conn, currency="EUR", issued="2026-09-10")
    rate(conn)
    t = buy(conn, amount)
    assert match(conn).linked == linked
    assert pairs(conn) == ({t: invoice} if linked else {})


def test_foreign_rate_is_from_previous_table(conn: sqlite3.Connection) -> None:
    mail(conn, currency="EUR", issued="2026-09-10")
    rate(conn)
    rate(conn, "2026-09-10", "5.0000")  # tabela z dnia płatności się nie liczy
    buy(conn, "-400.00")
    assert match(conn).linked == 1


@pytest.mark.parametrize("day", [None, "2026-08-20", "2026-09-10"])
def test_foreign_without_rate_does_not_link(conn: sqlite3.Connection, day: str | None) -> None:
    invoice = mail(conn, currency="EUR", issued="2026-09-10")
    if day:  # za stara albo z dnia płatności
        rate(conn, day)
    t = buy(conn, "-400.00")
    other = buy(conn, "-400.00", "SKLEP X")
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)
    assert offered(conn, t) == [invoice] and offered(conn, other) == []


@pytest.mark.parametrize(
    ("day", "linked"),
    [("2026-09-06", 0), ("2026-09-07", 1), ("2026-09-13", 1), ("2026-09-14", 0)],
)
def test_foreign_date_window(conn: sqlite3.Connection, day: str, linked: int) -> None:
    mail(conn, currency="EUR", issued="2026-09-10", due="2026-09-30")
    rate(conn, "2026-09-05")
    buy(conn, "-400.00", day=day)
    assert match(conn).linked == linked


def test_foreign_needs_seller_and_no_review(conn: sqlite3.Connection) -> None:
    mail(conn, currency="EUR", issued="2026-09-10")
    mail(conn, "FV/TEST/1002/26", "50.00", currency="EUR", issued="2026-09-10", needs_review=True)
    rate(conn)
    buy(conn, "-400.00", "SKLEP X")
    buy(conn, "-200.00")
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)


def test_foreign_two_payments_stay_unlinked(conn: sqlite3.Connection) -> None:
    mail(conn, currency="EUR", issued="2026-09-10")
    rate(conn)
    buy(conn, "-400.00")
    buy(conn, "-410.00", day="2026-09-11")
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)


def test_foreign_two_invoices_stay_unlinked(conn: sqlite3.Connection) -> None:
    mail(conn, currency="EUR", issued="2026-09-10")
    mail(conn, "FV/TEST/1002/26", "101.00", currency="EUR", issued="2026-09-10")
    rate(conn)
    buy(conn, "-404.00")
    assert match(conn) == invoice_link.MatchResult(0, 2, 0)


def test_foreign_rejected_pair_does_not_return(conn: sqlite3.Connection) -> None:
    mail(conn, currency="EUR", issued="2026-09-10")
    rate(conn)
    t = buy(conn, "-400.00")
    assert match(conn).linked == 1
    with ledger.transaction(conn):
        invoice_link.unlink(conn, t)
    assert match(conn).linked == 0
    assert offered(conn, t) == []


def test_foreign_number_out_of_range_blocks_amount_pass(conn: sqlite3.Connection) -> None:
    mail(conn, currency="EUR", issued="2026-09-10")
    rate(conn)
    buy(conn, "-10.00", f"TESTEX {NUMBER}")
    buy(conn, "-400.00")
    assert match(conn).linked == 0


def test_foreign_media_invoice_never_matches_by_rate(conn: sqlite3.Connection) -> None:
    inv(conn, currency="EUR", issued="2026-09-10")
    rate(conn)
    pay(conn, "-400.00")
    assert match(conn).linked == 0


# --- numer w tytule dowolnego wydatku --------------------------------------------------------


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("seller", [SELLER, None])
def test_number_with_amount_links_without_seller(
    conn: sqlite3.Connection, review: bool, seller: str | None
) -> None:
    invoice = mail(conn, seller=seller, needs_review=review)
    t = buy(conn, "-100.00", f"PRZELEW {NUMBER}", day="2027-03-01")
    assert offered(conn, t) == [invoice]
    assert match(conn) == invoice_link.MatchResult(1, 0, 0)
    assert pairs(conn) == {t: invoice} and status(conn, t) == "auto"


def test_number_without_seller_works_without_issue_date(conn: sqlite3.Connection) -> None:
    mail(conn, issued=None)
    buy(conn, "-100.00", "PRZELEW", f"za {NUMBER}")
    assert match(conn).linked == 1


def test_number_with_operator_fee_without_seller(conn: sqlite3.Connection) -> None:
    mail(conn, seller="P4")
    buy(conn, "-101.99", f"PRZELEW {NUMBER}", day="2027-03-01")
    assert match(conn).linked == 1


@pytest.mark.parametrize(("amount", "linked"), [("-400.00", 1), ("-420.00", 0)])
@pytest.mark.parametrize("review", [False, True])
def test_number_foreign_needs_rate_range(
    conn: sqlite3.Connection, amount: str, linked: int, review: bool
) -> None:
    invoice = mail(conn, currency="EUR", needs_review=review)
    rate(conn, "2027-02-26")
    t = buy(conn, amount, f"PRZELEW {NUMBER}", day="2027-03-01")
    assert offered(conn, t) == ([invoice] if linked else [])
    assert match(conn).linked == linked


@pytest.mark.parametrize(("number", "linked"), [("AB/1234", 0), ("AB/12345", 1), ("ABCD/EFGH", 0)])
def test_number_without_seller_must_be_long_with_digits(
    conn: sqlite3.Connection, number: str, linked: int
) -> None:
    mail(conn, number)
    buy(conn, "-100.00", f"PRZELEW {number}", day="2027-03-01")
    assert match(conn).linked == linked


def test_number_without_seller_two_payments(conn: sqlite3.Connection) -> None:
    mail(conn, needs_review=True)
    buy(conn, "-100.00", f"PRZELEW {NUMBER}")
    buy(conn, "-100.00", f"PRZELEW {NUMBER}", day="2026-09-11")
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)


def test_number_without_seller_two_invoices(conn: sqlite3.Connection) -> None:
    mail(conn)
    mail(conn, f"{NUMBER} (Inny)", seller="Inny Dostawca")
    buy(conn, "-100.00", f"PRZELEW {NUMBER}")
    assert match(conn) == invoice_link.MatchResult(0, 2, 0)


def test_number_without_seller_rejected_pair(conn: sqlite3.Connection) -> None:
    mail(conn)
    t = buy(conn, "-100.00", f"PRZELEW {NUMBER}")
    assert match(conn).linked == 1
    with ledger.transaction(conn):
        invoice_link.unlink(conn, t)
    assert match(conn).linked == 0
    assert offered(conn, t) == []


def test_number_without_seller_not_for_media(conn: sqlite3.Connection) -> None:
    inv(conn)
    pay(conn, "-100.00", f"PRZELEW {NUMBER}")
    assert match(conn).linked == 0


# --- pośrednik płatności ---------------------------------------------------------------------


@pytest.mark.parametrize("description", ["ALLEGRO 123", "PAYPRO SA", "PAYU XX", "Przelewy24 zakup"])
def test_intermediary_links_exact_amount(conn: sqlite3.Connection, description: str) -> None:
    invoice = mail(conn)
    t = buy(conn, description=description)
    assert match(conn) == invoice_link.MatchResult(1, 0, 0)
    assert pairs(conn) == {t: invoice} and status(conn, t) == "auto"


def test_intermediary_in_merchant(conn: sqlite3.Connection) -> None:
    mail(conn)
    buy(conn, description="zakup", merchant="Allegro")
    assert match(conn).linked == 1


@pytest.mark.parametrize(
    ("amount", "day"),
    [("-100.01", "2026-09-10"), ("-100.00", "2026-08-24"), ("-100.00", "2026-09-19")],
)
def test_intermediary_amount_and_window(conn: sqlite3.Connection, amount: str, day: str) -> None:
    mail(conn)
    buy(conn, amount, "PAYU XX", day=day)
    assert match(conn) == invoice_link.MatchResult(0, 0, 1)


@pytest.mark.parametrize("over", [{"needs_review": True}, {"currency": "EUR"}, {"amount": "99.00"}])
def test_intermediary_only_clean_zloty(conn: sqlite3.Connection, over: dict[str, Any]) -> None:
    mail(conn, **over)
    rate(conn, mid="1.0000")
    buy(conn, description="PAYU XX")
    assert match(conn).linked == 0


def test_intermediary_not_for_media(conn: sqlite3.Connection) -> None:
    inv(conn)
    pay(conn, "-100.00", "PAYU XX")
    assert match(conn).linked == 0


def test_intermediary_two_payments(conn: sqlite3.Connection) -> None:
    mail(conn)
    buy(conn, description="PAYU XX")
    buy(conn, description="ALLEGRO", day="2026-09-11")
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)


def test_intermediary_doubtful_invoice_competes(conn: sqlite3.Connection) -> None:
    mail(conn)
    mail(conn, "FV/TEST/1002/26", seller="Inny Dostawca", needs_review=True)
    buy(conn, description="PAYU XX")
    assert match(conn).linked == 0


def test_intermediary_two_invoices(conn: sqlite3.Connection) -> None:
    mail(conn)
    mail(conn, "FV/TEST/1002/26", seller="Inny Dostawca")
    buy(conn, description="PAYU XX")
    assert match(conn) == invoice_link.MatchResult(0, 2, 0)


def test_intermediary_not_when_seller_payment_exists(conn: sqlite3.Connection) -> None:
    mail(conn)
    buy(conn, day="2026-09-05")
    buy(conn, day="2026-09-06")
    buy(conn, description="PAYU XX")
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)


def test_intermediary_not_when_number_is_in_a_title(conn: sqlite3.Connection) -> None:
    mail(conn)
    buy(conn, "-1.00", f"TESTEX {NUMBER}")
    buy(conn, "-1.00", f"TESTEX {NUMBER}")
    buy(conn, description="PAYU XX")
    assert match(conn) == invoice_link.MatchResult(0, 1, 0)


def test_intermediary_leaves_payment_wanted_by_seller(conn: sqlite3.Connection) -> None:
    mail(conn)
    mail(conn, "FV/TEST/1002/26")
    mail(conn, "FV/TEST/1003/26", seller="Inny Dostawca")
    buy(conn, description="ALLEGRO TESTEX")
    assert match(conn).linked == 0


def test_intermediary_skips_payment_naming_another_invoice(conn: sqlite3.Connection) -> None:
    mail(conn)
    inv(conn, "FV/TEST/7777/26", "7.00", source="mpwik")
    buy(conn, description="PAYU FV/TEST/7777/26")
    assert match(conn).linked == 0


def test_intermediary_rejected_pair(conn: sqlite3.Connection) -> None:
    mail(conn)
    t = buy(conn, description="PAYU XX")
    assert match(conn).linked == 1
    with ledger.transaction(conn):
        invoice_link.unlink(conn, t)
    assert match(conn).linked == 0
    assert offered(conn, t) == []


# --- wybór ręczny w obcej walucie ------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "amount", "shown"),
    [
        ("2026-09-13", "-400.00", True),
        ("2026-09-14", "-400.00", False),
        ("2026-09-10", "-420.00", False),
    ],
)
def test_foreign_choice_by_amount_without_seller(
    conn: sqlite3.Connection, day: str, amount: str, shown: bool
) -> None:
    invoice = mail(conn, currency="EUR", issued="2026-09-10", needs_review=True)
    rate(conn)
    t = buy(conn, amount, "BRAMKA", day=day)
    assert offered(conn, t) == ([invoice] if shown else [])


# --- kursy dla walut faktur ------------------------------------------------------------------

TODAY = date(2026, 10, 20)


def _nbp(calls: list[tuple[str, date, date]]) -> fx.Fetch:
    async def get(cur: str, start: date, end: date) -> dict[date, Decimal]:
        calls.append((cur, start, end))
        days = (start + timedelta(days=n) for n in range((end - start).days + 1))
        return {d: Decimal("4.0000") for d in days}

    return get


async def test_invoice_rates_from_oldest_foreign_invoice(conn: sqlite3.Connection) -> None:
    calls: list[tuple[str, date, date]] = []
    mail(conn)
    await fx.refresh_invoices(conn, TODAY, _nbp(calls))
    assert calls == []  # same złotówki
    mail(conn, "FV/TEST/1002/26", currency="EUR", issued="2026-09-01")
    mail(conn, "FV/TEST/1003/26", currency="EUR", issued="2026-08-01")
    mail(conn, "FV/TEST/1004/26", currency="USD", issued=None)
    mail(conn, "FV/TEST/1005/26", currency="")
    await fx.refresh_invoices(conn, TODAY, _nbp(calls))
    assert calls == [("EUR", date(2026, 8, 1) - timedelta(days=200), TODAY)]
    await fx.refresh_invoices(conn, TODAY, _nbp(calls))
    assert len(calls) == 1  # świeże
    later = TODAY + timedelta(days=5)
    await fx.refresh_invoices(conn, later, _nbp(calls))
    assert calls[-1] == ("EUR", TODAY, later)  # tylko brakujący koniec


async def test_invoice_rates_fill_history_before_recent_tables(conn: sqlite3.Connection) -> None:
    calls: list[tuple[str, date, date]] = []
    mail(conn, currency="EUR", issued="2026-09-01")
    start = date(2026, 9, 1) - timedelta(days=200)
    rate(conn, TODAY.isoformat())  # świeży kurs konta, bez historii
    await fx.refresh_invoices(conn, TODAY, _nbp(calls))
    assert calls == [("EUR", start, TODAY)]


async def test_invoice_rates_fill_hole(conn: sqlite3.Connection) -> None:
    calls: list[tuple[str, date, date]] = []
    mail(conn, currency="EUR", issued="2026-09-01")
    start = date(2026, 9, 1) - timedelta(days=200)
    fx.store(conn, "EUR", {start: Decimal(4), TODAY: Decimal(4)})
    await fx.refresh_invoices(conn, TODAY, _nbp(calls))
    assert calls == [("EUR", start, TODAY)]


async def test_invoice_rates_never_raise(conn: sqlite3.Connection) -> None:
    calls: list[str] = []

    async def broken(cur: str, start: date, end: date) -> dict[date, Decimal]:
        calls.append(cur)
        raise httpx.ConnectError("test")

    mail(conn, currency="EUR")
    mail(conn, "FV/TEST/1002/26", currency="USD")
    await fx.refresh_invoices(conn, TODAY, broken)
    assert calls == ["EUR", "USD"]
    conn.execute("DROP TABLE fx_rate")
    await fx.refresh_invoices(conn, TODAY, broken)


@pytest.mark.parametrize("fails", [False, True])
async def test_service_fetches_rates_before_linking(
    service: Service, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    _account(service.conn)
    today = service.now().date()
    mail(service.conn, currency="EUR", issued=today.isoformat(), due=None)
    mail(service.conn, "FV/TEST/1002/26", seller="Inny Dostawca", issued=today.isoformat())
    foreign = buy(service.conn, "-400.00", day=today.isoformat())
    zloty = buy(service.conn, "-100.00", "INNY DOSTAWCA", day=today.isoformat())

    async def get(cur: str, start: date, end: date) -> dict[date, Decimal]:
        if fails:
            raise httpx.ConnectError("test")
        return {end - timedelta(days=1): Decimal("4.0000")}

    monkeypatch.setattr(fx, "fetch", get)
    assert await service.import_invoices() == invoices.StoreResult(added=0, updated=0)
    assert set(pairs(service.conn)) == ({zloty} if fails else {zloty, foreign})


@pytest.mark.parametrize("description", ["SKLEP UL. ALLEGROWA 5", "PAYUP SERWIS"])
def test_intermediary_needs_whole_word(conn: sqlite3.Connection, description: str) -> None:
    mail(conn)
    buy(conn, description=description)
    assert match(conn).linked == 0


def test_rejected_doubtful_invoice_does_not_block_intermediary(conn: sqlite3.Connection) -> None:
    clean = mail(conn)
    doubtful = mail(conn, "FV/TEST/1002/26", needs_review=True)
    t = buy(conn, description="PAYU XX")
    conn.execute("INSERT INTO txn_invoice_reject (txn_id, invoice_id) VALUES (?, ?)", (t, doubtful))
    assert match(conn).linked == 1
    assert pairs(conn) == {t: clean}


async def test_invoice_rates_history_is_bounded(conn: sqlite3.Connection) -> None:
    calls: list[tuple[str, date, date]] = []
    mail(conn, currency="EUR", issued="0001-03-01", due=None)
    await fx.refresh_invoices(conn, TODAY, _nbp(calls))
    assert calls == [("EUR", TODAY - fx.INVOICE_MAX_AGE - fx.INVOICE_HISTORY, TODAY)]


async def test_invoice_rates_empty_result_is_logged(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    async def nothing(cur: str, start: date, end: date) -> dict[date, Decimal]:
        return {}

    mail(conn, currency="RSD")
    await fx.refresh_invoices(conn, TODAY, nothing)
    assert "RSD" in caplog.text


# --- korekty (M40 E3) -----------------------------------------------------------------------


def test_correction_never_links_to_expense(conn: sqlite3.Connection) -> None:
    correction = inv(conn, kind="korekta")
    txn_id = pay(conn, description=f"TAURON {NUMBER}")
    assert match(conn) == invoice_link.MatchResult(0, 0, 0)
    assert pairs(conn) == {}
    assert invoice_link.choices(conn, txn_id) == []
    with ledger.transaction(conn):
        assert not invoice_link.choose(conn, txn_id, correction)


def test_correction_is_not_unpaid(conn: sqlite3.Connection) -> None:
    inv(conn, kind="korekta")
    assert invoice_link.unpaid(conn) == []
