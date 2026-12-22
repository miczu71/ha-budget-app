"""Magazyn faktur (M37 E3): odczyt `/share/faktury/<źródło>`, zapis do bazy, trasa PDF."""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from budget import __main__ as entry
from budget import fx, invoice_link, invoices, ledger, sync_service
from budget.ha_client import HAClient
from budget.service import Service
from budget.settings import Settings
from budget.storage import db
from budget.web.app import create_app

from .test_categorize_engine import add


def _item(number: str = "F/TEST/1/26", **over: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "numer": number,
        "data_wystawienia": "2026-01-05",
        "termin_platnosci": "2026-01-19",
        "kwota": 12.3,
        "do_zaplaty": 12,
        "status": "nieoplacona",
        "brutto": 15.5,
        "okres_od": "2025-12-01",
        "okres_do": "2025-12-31",
        "pdf": "F_TEST_1_26.pdf",
    }
    item.update(over)
    return item


def _write(root: Path, source: str, items: list[Any] | str) -> Path:
    directory = root / source
    directory.mkdir(parents=True, exist_ok=True)
    text = items if isinstance(items, str) else json.dumps({"zrodlo": "inne", "faktury": items})
    (directory / "faktury.json").write_text(text, encoding="utf-8")
    return directory


# --- load -----------------------------------------------------------------------------------


def test_load_two_sources(tmp_path: Path) -> None:
    _write(tmp_path, "alfa", [_item()])
    _write(tmp_path, "beta-2", [_item("F/TEST/2/26", status="oplacona")])
    first, second = invoices.load(tmp_path)
    assert first == invoices.Invoice(
        source="alfa",  # nazwa katalogu, nie pole `zrodlo`
        number="F/TEST/1/26",
        issued_on="2026-01-05",
        due_on="2026-01-19",
        amount=Decimal("12.30"),
        due_amount=Decimal("12.00"),
        gross=Decimal("15.50"),
        status="nieoplacona",
        period_from="2025-12-01",
        period_to="2025-12-31",
        pdf="F_TEST_1_26.pdf",
    )
    assert (second.source, second.number, second.status) == ("beta-2", "F/TEST/2/26", "oplacona")


def test_load_missing_is_silent(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert invoices.load(tmp_path / "brak") == []
    (tmp_path / "pusty").mkdir()
    (tmp_path / "plik.txt").write_text("x", encoding="utf-8")
    _write(tmp_path, "Zla.Nazwa", [_item()])
    assert invoices.load(tmp_path) == []
    assert not caplog.records


@pytest.mark.parametrize("text", ["{nie json", "[]", '{"faktury": {}}', "{}"])
def test_load_bad_source_is_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, text: str
) -> None:
    _write(tmp_path, "alfa", text)
    _write(tmp_path, "beta", [_item()])
    assert [i.source for i in invoices.load(tmp_path)] == ["beta"]
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_load_faulty_items(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    bad: list[Any] = [
        "tekst",
        _item(""),
        _item(numer=7),
        _item("F/TEST/3/26", kwota=None),
        _item("F/TEST/4/26", do_zaplaty="abc"),
        _item("F/TEST/5/26", kwota=""),
        _item("F/TEST/6/26", status="inny"),
        _item("F/TEST/7/26", status=["oplacona"]),
    ]
    good = _item(
        "F/TEST/8/26",
        data_wystawienia="wczoraj",
        termin_platnosci=None,
        okres_od=5,
        brutto="x",
        status="w_toku",
    )
    del good["okres_do"]
    del good["pdf"]
    _write(tmp_path, "alfa", [*bad, good, _item("F/TEST/9/26", status="czesciowo")])
    first, second = invoices.load(tmp_path)
    assert (first.number, second.number) == ("F/TEST/8/26", "F/TEST/9/26")
    assert (first.issued_on, first.due_on, first.period_from, first.period_to) == (None,) * 4
    assert first.gross is None and first.pdf is None
    (record,) = caplog.records
    assert str(len(bad)) in record.getMessage()
    assert "F/TEST" not in record.getMessage()


def test_load_mail_fields(tmp_path: Path) -> None:
    item = _item(
        sprzedawca="  Sklep X  ",
        nip=" 0000000000 ",
        waluta="EUR",
        do_sprawdzenia=True,
        pozycje=[{"nazwa": " Rzecz A ", "kwota": 10}, {"nazwa": "Rzecz B", "kwota": "2,30"}],
    )
    _write(tmp_path, "poczta", [item])
    (invoice,) = invoices.load(tmp_path)
    assert (invoice.seller, invoice.seller_nip) == ("Sklep X", "0000000000")
    assert (invoice.currency, invoice.needs_review) == ("EUR", True)
    assert invoice.items == (
        invoices.Item("Rzecz A", Decimal("10.00")),
        invoices.Item("Rzecz B", Decimal("2.30")),
    )


def test_load_old_source_defaults(tmp_path: Path) -> None:
    _write(tmp_path, "alfa", [_item()])
    (invoice,) = invoices.load(tmp_path)
    assert (invoice.seller, invoice.seller_nip) == (None, None)
    assert (invoice.currency, invoice.needs_review, invoice.items) == ("PLN", False, ())


@pytest.mark.parametrize("value", ["", "   ", 7, None, ["Sklep X"]])
def test_load_bad_seller_is_none(tmp_path: Path, value: Any) -> None:
    _write(tmp_path, "poczta", [_item(sprzedawca=value, nip=value)])
    (invoice,) = invoices.load(tmp_path)
    assert (invoice.seller, invoice.seller_nip) == (None, None)


@pytest.mark.parametrize(
    ("value", "currency"),
    [
        ("PLN", "PLN"),
        ("eur", "EUR"),
        ("", ""),
        ("złote", ""),
        ("zł", ""),
        ("EURO", ""),
        ("E1R", ""),
        ("EUR\n", ""),
        (None, ""),
        (978, ""),
    ],
)
def test_load_currency(tmp_path: Path, value: Any, currency: str) -> None:
    _write(tmp_path, "poczta", [_item(waluta=value)])
    (invoice,) = invoices.load(tmp_path)
    assert invoice.currency == currency


@pytest.mark.parametrize("value", [False, 1, "true", "tak", None])
def test_load_needs_review_only_json_true(tmp_path: Path, value: Any) -> None:
    _write(tmp_path, "poczta", [_item(do_sprawdzenia=value)])
    (invoice,) = invoices.load(tmp_path)
    assert invoice.needs_review is False


def test_load_faulty_positions_are_skipped(tmp_path: Path) -> None:
    positions: list[Any] = [
        "tekst",
        {"kwota": 1},
        {"nazwa": "  ", "kwota": 1},
        {"nazwa": 5, "kwota": 1},
        {"nazwa": "Rzecz A"},
        {"nazwa": "Rzecz B", "kwota": "abc"},
        {"nazwa": "Rzecz C", "kwota": ""},
        {"nazwa": "Rzecz D", "kwota": -1.5},
    ]
    _write(tmp_path, "poczta", [_item(pozycje=positions)])
    found = invoices.load(tmp_path)
    assert found[0].items == (invoices.Item("Rzecz D", Decimal("-1.50")),)
    assert found.complete == {"poczta"}


@pytest.mark.parametrize("value", [None, "tekst", 5, {"nazwa": "Rzecz A", "kwota": 1}])
def test_load_positions_not_a_list(tmp_path: Path, value: Any) -> None:
    _write(tmp_path, "poczta", [_item(pozycje=value)])
    found = invoices.load(tmp_path)
    assert found[0].items == () and found.complete == {"poczta"}


@pytest.mark.parametrize(
    "name",
    ["../x.pdf", "a/b.pdf", ".ukryty.pdf", "x.txt", "x.pdf\n", "", 5, "/etc/x.pdf"],
)
def test_load_rejects_pdf_names(tmp_path: Path, name: Any) -> None:
    _write(tmp_path, "alfa", [_item(pdf=name)])
    (invoice,) = invoices.load(tmp_path)
    assert invoice.pdf is None


# --- store ----------------------------------------------------------------------------------


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = db.connect(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def clock_iso(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    now = ["2026-01-06T10:00:00+00:00"]
    monkeypatch.setattr(db, "now_iso", lambda: now[0])
    return now


def _invoice(**over: Any) -> invoices.Invoice:
    base = invoices.Invoice(
        source="alfa",
        number="F/TEST/1/26",
        issued_on="2026-01-05",
        due_on="2026-01-19",
        amount=Decimal("12.30"),
        due_amount=Decimal("12.30"),
        gross=None,
        status="nieoplacona",
        period_from=None,
        period_to=None,
        pdf="F_TEST_1_26.pdf",
    )
    return replace(base, **over)


def _store(conn: sqlite3.Connection, *items: invoices.Invoice) -> invoices.StoreResult:
    with ledger.transaction(conn):
        return invoices.store(conn, list(items))


def _rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM invoice ORDER BY id")]


def test_store_adds(conn: sqlite3.Connection, clock_iso: list[str]) -> None:
    result = _store(conn, _invoice(), _invoice(source="beta", gross=Decimal("15")))
    assert result == invoices.StoreResult(added=2, updated=0)
    first, second = _rows(conn)
    assert first == {
        "id": first["id"],
        "source": "alfa",
        "number": "F/TEST/1/26",
        "issued_on": "2026-01-05",
        "due_on": "2026-01-19",
        "amount": "12.30",
        "due_amount": "12.30",
        "gross": None,
        "status": "nieoplacona",
        "period_from": None,
        "period_to": None,
        "pdf": "F_TEST_1_26.pdf",
        "first_seen": clock_iso[0],
        "updated_at": clock_iso[0],
        "missing_since": None,
        "seller": None,
        "seller_nip": None,
        "currency": "PLN",
        "needs_review": 0,
        "kind": "faktura",
        "corrects": None,
    }
    assert (second["source"], second["gross"]) == ("beta", "15.00")


def test_store_unchanged_and_changed(conn: sqlite3.Connection, clock_iso: list[str]) -> None:
    _store(conn, _invoice())
    before = _rows(conn)
    clock_iso[0] = "2026-01-07T10:00:00+00:00"
    assert _store(conn, _invoice()) == invoices.StoreResult(added=0, updated=0)
    assert _rows(conn) == before
    paid = _invoice(status="oplacona", due_amount=Decimal(0))
    assert _store(conn, paid) == invoices.StoreResult(added=0, updated=1)
    (row,) = _rows(conn)
    assert (row["id"], row["status"], row["due_amount"]) == (before[0]["id"], "oplacona", "0.00")
    assert row["first_seen"] == before[0]["first_seen"]
    assert row["updated_at"] == clock_iso[0]


def test_store_never_deletes(conn: sqlite3.Connection) -> None:
    _store(conn, _invoice(), _invoice(number="F/TEST/2/26"))
    _store(conn, _invoice())
    _store(conn)
    assert [r["number"] for r in _rows(conn)] == ["F/TEST/1/26", "F/TEST/2/26"]


def test_store_keeps_pdf(conn: sqlite3.Connection, clock_iso: list[str]) -> None:
    _store(conn, _invoice())
    before = _rows(conn)
    clock_iso[0] = "2026-01-07T10:00:00+00:00"
    assert _store(conn, _invoice(pdf=None)) == invoices.StoreResult(added=0, updated=0)
    assert _rows(conn) == before
    assert _store(conn, _invoice(pdf="nowy.pdf")).updated == 1
    assert _rows(conn)[0]["pdf"] == "nowy.pdf"


def _item_rows(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    sql = (
        "SELECT invoice_id, position, name, amount FROM invoice_item ORDER BY invoice_id, position"
    )
    return [tuple(r) for r in conn.execute(sql)]


ITEMS = (invoices.Item("Rzecz B", Decimal("10")), invoices.Item("Rzecz A", Decimal("2.3")))


def _mail(**over: Any) -> invoices.Invoice:
    fields: dict[str, Any] = {
        "source": "poczta",
        "seller": "Sklep X",
        "seller_nip": "0000000000",
        "currency": "EUR",
        "needs_review": True,
        "items": ITEMS,
    }
    return _invoice(**{**fields, **over})


def test_store_mail_fields_and_positions(conn: sqlite3.Connection) -> None:
    _store(conn, _mail())
    (row,) = _rows(conn)
    assert (row["seller"], row["seller_nip"]) == ("Sklep X", "0000000000")
    assert (row["currency"], row["needs_review"]) == ("EUR", 1)
    assert _item_rows(conn) == [
        (row["id"], 0, "Rzecz B", "10.00"),
        (row["id"], 1, "Rzecz A", "2.30"),
    ]


def test_store_same_mail_changes_nothing(conn: sqlite3.Connection, clock_iso: list[str]) -> None:
    _store(conn, _mail())
    before = (_rows(conn), _item_rows(conn))
    clock_iso[0] = "2026-01-07T10:00:00+00:00"
    changes = conn.total_changes
    assert _store(conn, _mail()) == invoices.StoreResult(added=0, updated=0)
    assert conn.total_changes == changes
    assert (_rows(conn), _item_rows(conn)) == before


@pytest.mark.parametrize(
    "items",
    [
        ITEMS[::-1],  # sama kolejność
        ITEMS[:1],
        (ITEMS[0], invoices.Item("Rzecz A", Decimal("2.31"))),
        (*ITEMS, invoices.Item("Rzecz C", Decimal(1))),
        (),
    ],
)
def test_store_changed_positions_only(
    conn: sqlite3.Connection, clock_iso: list[str], items: tuple[invoices.Item, ...]
) -> None:
    _store(conn, _mail(), _mail(number="F/TEST/2/26"))
    other = _item_rows(conn)[2:]
    clock_iso[0] = "2026-01-07T10:00:00+00:00"
    result = _store(conn, _mail(items=items))
    assert result == invoices.StoreResult(added=0, updated=1)
    first, second = _rows(conn)
    assert first["updated_at"] == clock_iso[0] != second["updated_at"]
    expected = [(first["id"], n, i.name, f"{i.amount:.2f}") for n, i in enumerate(items)]
    assert _item_rows(conn) == expected + other


def test_delete_invoice_removes_positions(conn: sqlite3.Connection) -> None:
    _store(conn, _mail())
    conn.execute("DELETE FROM invoice")
    assert _item_rows(conn) == []


def test_migration_035_keeps_existing_invoices(conn: sqlite3.Connection) -> None:
    _store(conn, _invoice())
    conn.execute("DROP TABLE invoice_item")  # stan sprzed migracji 035
    for column in ("seller", "seller_nip", "currency", "needs_review", "kind", "corrects"):
        conn.execute(f"ALTER TABLE invoice DROP COLUMN {column}")
    for column in (
        "reference_index",
        "reset_months",
        "day_count",
        "round_installment",
        "first_payment_date",
    ):  # i sprzed 038
        conn.execute(f"ALTER TABLE loan DROP COLUMN {column}")
    conn.execute("ALTER TABLE series DROP COLUMN start_month")  # i sprzed 039
    conn.execute("DROP TABLE loan_reprice")  # i sprzed 040
    for column in (
        "compare_loan_id",
        "compare_principal",
        "compare_principal_date",
        "compare_first_payment_date",
    ):  # i sprzed 041
        conn.execute(f"ALTER TABLE loan DROP COLUMN {column}")
    conn.execute("DROP TABLE loan_bank")  # i sprzed 042
    conn.execute("PRAGMA user_version = 34")
    assert db.migrate(conn) >= 35
    (row,) = _rows(conn)
    assert (row["number"], row["seller"], row["currency"], row["needs_review"]) == (
        "F/TEST/1/26",
        None,
        "PLN",
        0,
    )
    assert _item_rows(conn) == []


# --- korekta (M40 E3) -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("over", "kind", "corrects"),
    [
        ({}, "faktura", None),
        ({"rodzaj": "faktura"}, "faktura", None),
        ({"rodzaj": "inne", "koryguje": 5}, "faktura", None),
        ({"rodzaj": "korekta", "koryguje": None}, "korekta", None),
        ({"rodzaj": "korekta", "koryguje": " F/TEST/0/26 "}, "korekta", "F/TEST/0/26"),
    ],
)
def test_load_correction(
    tmp_path: Path, over: dict[str, Any], kind: str, corrects: str | None
) -> None:
    _write(tmp_path, "alfa", [_item(**over)])
    (found,) = invoices.load(tmp_path)
    assert (found.kind, found.corrects) == (kind, corrects)


def test_store_correction_and_change(conn: sqlite3.Connection) -> None:
    _store(conn, _invoice())
    changed = _invoice(kind="korekta", corrects="F/TEST/0/26")
    assert _store(conn, changed) == invoices.StoreResult(added=0, updated=1)
    (row,) = _rows(conn)
    assert (row["kind"], row["corrects"]) == ("korekta", "F/TEST/0/26")
    assert _store(conn, changed) == invoices.StoreResult(added=0, updated=0)


# --- faktura nieobecna w pliku źródła -------------------------------------------------------


def _import(conn: sqlite3.Connection, root: Path) -> invoices.StoreResult:
    with ledger.transaction(conn):
        return invoices.store(conn, invoices.load(root))


def _missing(conn: sqlite3.Connection) -> dict[str, str | None]:
    return {f"{r['source']}:{r['number']}": r["missing_since"] for r in _rows(conn)}


def test_missing_invoice_is_marked_and_returns(
    conn: sqlite3.Connection, tmp_path: Path, clock_iso: list[str]
) -> None:
    both = [_item(), _item("F/TEST/2/26")]
    _write(tmp_path, "alfa", both)
    _write(tmp_path, "beta", [_item()])
    _import(conn, tmp_path)
    assert set(_missing(conn).values()) == {None}

    first = clock_iso[0] = "2026-01-07T10:00:00+00:00"
    _write(tmp_path, "alfa", [_item()])
    _import(conn, tmp_path)
    expected = {"alfa:F/TEST/1/26": None, "alfa:F/TEST/2/26": first, "beta:F/TEST/1/26": None}
    assert _missing(conn) == expected
    assert [b.source for b in invoice_link.unpaid(conn)] == ["alfa", "beta"]

    clock_iso[0] = "2026-01-08T10:00:00+00:00"
    _import(conn, tmp_path)
    assert _missing(conn) == expected  # data pierwszego zniknięcia zostaje

    _write(tmp_path, "alfa", both)
    assert _import(conn, tmp_path).added == 0
    assert set(_missing(conn).values()) == {None}
    assert len(invoice_link.unpaid(conn)) == 3


def test_empty_complete_file_marks_all(conn: sqlite3.Connection, tmp_path: Path) -> None:
    _write(tmp_path, "alfa", [_item()])
    _import(conn, tmp_path)
    _write(tmp_path, "alfa", [])
    _import(conn, tmp_path)
    assert None not in _missing(conn).values()
    assert invoice_link.unpaid(conn) == []
    assert len(_rows(conn)) == 1  # historia zostaje


@pytest.mark.parametrize("text", [None, "{nie json", "{}", [_item("")]])
def test_incomplete_file_marks_nothing(
    conn: sqlite3.Connection, tmp_path: Path, text: str | list[Any] | None
) -> None:
    directory = _write(tmp_path, "alfa", [_item()])
    _import(conn, tmp_path)
    if text is None:
        (directory / "faktury.json").unlink()
    else:
        _write(tmp_path, "alfa", text)
    _import(conn, tmp_path)
    assert set(_missing(conn).values()) == {None}


def test_missing_invoice_keeps_payment_link(conn: sqlite3.Connection, tmp_path: Path) -> None:
    _write(tmp_path, "alfa", [_item()])
    _import(conn, tmp_path)
    conn.execute(
        "INSERT INTO account (id, kind, currency, created_at) VALUES (1, 'current', 'PLN', 'x')"
    )
    txn_id = add(conn, "-12.30", "transfer_out", "SKLEP X", day="2026-01-10")
    conn.execute("INSERT INTO txn_invoice VALUES (?, ?, 'chosen')", (txn_id, _rows(conn)[0]["id"]))
    _write(tmp_path, "alfa", [])
    _import(conn, tmp_path)
    assert list(invoice_link.links(conn)) == [txn_id]


# --- usługa ---------------------------------------------------------------------------------


@pytest.fixture
def service(tmp_path: Path, conn: sqlite3.Connection) -> Service:
    settings = Settings(
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "data",
        share_dir=tmp_path / "share",
    )
    return Service(settings, conn, HAClient(None), tz=ZoneInfo("Europe/Warsaw"))


def test_service_loads_invoices(service: Service, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="budget.service")
    assert service.settings.invoices_dir == service.settings.share_dir / "faktury"
    assert service.load_invoices() == invoices.StoreResult(added=0, updated=0)
    assert not caplog.records
    _write(service.settings.invoices_dir, "alfa", [_item()])
    assert service.load_invoices() == invoices.StoreResult(added=1, updated=0)
    assert len(_rows(service.conn)) == 1
    (record,) = caplog.records
    assert "F/TEST" not in record.getMessage()


def test_service_load_error_is_logged(
    service: Service, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*args: Any) -> None:
        service.conn.execute(
            "INSERT INTO invoice (source, number, amount, due_amount, status, first_seen, "
            "updated_at) VALUES ('alfa', 'F/TEST/1/26', '1.00', '1.00', 'oplacona', 'x', 'x')"
        )
        raise RuntimeError("test")

    monkeypatch.setattr(invoices, "store", boom)
    assert service.load_invoices() is None
    assert _rows(service.conn) == []  # transakcja wycofana
    assert [r.levelno for r in caplog.records] == [logging.ERROR]


async def test_sync_imports_invoices(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    result = sync_service.SyncResult("ok", "test", "2026-01-06T10:00:00+00:00")

    async def fake_sync(*args: Any, **kwargs: Any) -> sync_service.SyncResult:
        return result

    async def nothing() -> None:
        return None

    rated: list[bool] = []

    async def fake_rates(*args: Any) -> None:
        rated.append(True)

    monkeypatch.setattr(fx, "refresh_invoices", fake_rates)
    monkeypatch.setattr(service, "eb_client", contextlib.nullcontext)
    monkeypatch.setattr(sync_service, "sync", fake_sync)
    monkeypatch.setattr(service, "refresh", nothing)
    monkeypatch.setattr(service, "refresh_calendar", nothing)
    monkeypatch.setattr(service, "suggest_later", lambda: None)
    _write(service.settings.invoices_dir, "alfa", [_item()])
    assert await service.sync("test") is result
    assert [r["number"] for r in _rows(service.conn)] == ["F/TEST/1/26"]
    assert rated == [True]  # kursy walut faktur dociągnięte przy synchronizacji


async def test_start_imports_invoices(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    class Server:
        def __init__(self, config: Any) -> None:
            self.config = config

        async def serve(self) -> None:
            return None

    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setattr(entry.uvicorn, "Server", Server)
    _write(service.settings.invoices_dir, "alfa", [_item()])
    await entry.serve(service.settings)
    started = db.connect(service.settings.db_path)
    try:
        assert [r["number"] for r in _rows(started)] == ["F/TEST/1/26"]
    finally:
        started.close()


# --- PDF ------------------------------------------------------------------------------------

PROXY = ("172.30.32.2", 50000)
PDF = b"%PDF-1.4 test"


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(service), client=PROXY)
    async with httpx.AsyncClient(transport=transport, base_url="http://addon") as c:
        yield c


def _stored_pdf(service: Service) -> tuple[Path, int]:
    directory = _write(service.settings.invoices_dir, "alfa", [_item()])
    (directory / "F_TEST_1_26.pdf").write_bytes(PDF)
    service.load_invoices()
    return directory, _rows(service.conn)[0]["id"]


async def test_pdf_served(service: Service, client: httpx.AsyncClient) -> None:
    _, invoice_id = _stored_pdf(service)
    r = await client.get(f"/faktury/{invoice_id}/pdf")
    assert r.status_code == 200 and r.content == PDF
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == 'inline; filename="F_TEST_1_26.pdf"'


async def test_pdf_missing(service: Service, client: httpx.AsyncClient) -> None:
    directory, invoice_id = _stored_pdf(service)
    assert (await client.get(f"/faktury/{invoice_id + 1}/pdf")).status_code == 404
    (directory / "F_TEST_1_26.pdf").unlink()
    assert (await client.get(f"/faktury/{invoice_id}/pdf")).status_code == 404
    (directory / "F_TEST_1_26.pdf").mkdir()
    assert (await client.get(f"/faktury/{invoice_id}/pdf")).status_code == 404
    service.conn.execute("UPDATE invoice SET pdf = NULL")
    assert (await client.get(f"/faktury/{invoice_id}/pdf")).status_code == 404


async def test_pdf_symlink_outside(
    service: Service, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    directory, invoice_id = _stored_pdf(service)
    outside = tmp_path / "obcy.pdf"
    outside.write_bytes(PDF)
    (directory / "F_TEST_1_26.pdf").unlink()
    (directory / "F_TEST_1_26.pdf").symlink_to(outside)
    assert (await client.get(f"/faktury/{invoice_id}/pdf")).status_code == 404
    (directory / "F_TEST_1_26.pdf").unlink()
    (directory / "F_TEST_1_26.pdf").symlink_to("F_TEST_1_26.pdf")  # pętla
    assert (await client.get(f"/faktury/{invoice_id}/pdf")).status_code == 404


@pytest.mark.parametrize("name", ["../beta/obcy.pdf", "faktury.json", ".ukryty.pdf", "{outside}"])
async def test_pdf_tampered_name(
    service: Service, client: httpx.AsyncClient, tmp_path: Path, name: str
) -> None:
    directory, invoice_id = _stored_pdf(service)
    outside = tmp_path / "obcy.pdf"
    other = _write(service.settings.invoices_dir, "beta", [])
    for path in (outside, other / "obcy.pdf", directory / ".ukryty.pdf"):
        path.write_bytes(PDF)
    service.conn.execute("UPDATE invoice SET pdf = ?", (name.format(outside=outside),))
    assert (await client.get(f"/faktury/{invoice_id}/pdf")).status_code == 404


def test_dropped_position_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _write(tmp_path, "poczta", [_item(pozycje=[{"nazwa": "Testowa", "kwota": "x"}])])

    invoices.load(tmp_path)

    assert "pominięte wadliwe pozycje faktury: 1" in caplog.text
