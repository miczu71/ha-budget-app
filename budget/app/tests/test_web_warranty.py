"""Panel M40 E2: ekrany „Gwarancje” i „Zwroty” oraz „zwracam” przy wydatku."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, timedelta

import httpx
import pytest

from budget import ledger, refunds, warranty
from budget.service import Service
from budget.storage.db import now_iso

from .test_categorize_engine import add
from .test_warranty import bought, inv
from .test_web import FIXTURES, INGRESS, _client
from .test_web import service as service

__all__ = ["service"]


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    service.conn.execute(
        "INSERT INTO account (id, kind, currency, created_at) VALUES (1, 'current', 'PLN', ?)",
        (now_iso(),),
    )
    async with _client(service) as c:
        yield c


def one_proposal(service: Service) -> int:
    bought(service.conn, inv(service.conn, seller="Sklep X"))
    warranty.propose(service.conn)
    return warranty.listing(service.conn)[0].id


async def test_tabs_on_invoices_and_warranties(client: httpx.AsyncClient) -> None:
    for path in ("/faktury", "/faktury/gwarancje", "/faktury/zwroty"):
        page = (await client.get(path)).text
        assert f'href="{INGRESS}/faktury/gwarancje"' in page
        assert f'href="{INGRESS}/faktury/zwroty"' in page


async def test_warranties_empty_state(client: httpx.AsyncClient) -> None:
    page = (await client.get("/faktury/gwarancje")).text
    assert "Brak propozycji" in page


async def test_accept_then_reject_flow(client: httpx.AsyncClient, service: Service) -> None:
    wid = one_proposal(service)
    assert "Do potwierdzenia" in (await client.get("/faktury/gwarancje")).text
    r = await client.post(f"/faktury/gwarancje/{wid}/accept", data={"months": "12"})
    assert r.status_code == 303
    row = service.conn.execute("SELECT status, months FROM warranty WHERE id = ?", (wid,))
    assert tuple(row.fetchone()) == ("active", 12)
    assert "Brak aktywnych gwarancji" not in (await client.get("/faktury/gwarancje")).text
    await client.post(f"/faktury/gwarancje/{wid}/reject")
    row = service.conn.execute("SELECT status FROM warranty WHERE id = ?", (wid,))
    assert row.fetchone()[0] == "rejected"


async def test_accept_bad_months_shows_error(client: httpx.AsyncClient, service: Service) -> None:
    wid = one_proposal(service)
    r = await client.post(f"/faktury/gwarancje/{wid}/accept", data={"months": "dwa"})
    assert r.status_code == 303
    assert "musi być liczbą" in (await client.get("/faktury/gwarancje")).text
    row = service.conn.execute("SELECT status FROM warranty WHERE id = ?", (wid,))
    assert row.fetchone()[0] == "proposed"


async def test_refund_expect_from_transaction_and_close(
    client: httpx.AsyncClient, service: Service
) -> None:
    txn_id = add(service.conn, "-120.00", description="SKLEP X ZWROT", day="2026-09-10")
    assert "zwracam" in (await client.get("/transactions")).text
    r = await client.post(f"/transactions/{txn_id}/refund", data={"amount": "", "due_on": ""})
    assert r.status_code == 200
    assert "czekam na zwrot" in r.text
    rows = refunds.listing(service.conn)
    assert len(rows) == 1 and rows[0].status == "open" and rows[0].txn_id == txn_id
    assert "termin" in (await client.get("/faktury/zwroty")).text
    r = await client.post(f"/faktury/zwroty/{rows[0].id}/close")
    assert r.status_code == 303
    assert refunds.listing(service.conn)[0].status == "closed"


async def test_refund_bad_amount_is_visible_at_transaction(
    client: httpx.AsyncClient, service: Service
) -> None:
    txn_id = add(service.conn, "-50.00", description="SKLEP X", day="2026-09-10")
    r = await client.post(f"/transactions/{txn_id}/refund", data={"amount": "abc", "due_on": ""})
    assert "musi być liczbą" in r.text
    assert refunds.listing(service.conn) == []


async def test_refund_past_due_is_error(client: httpx.AsyncClient, service: Service) -> None:
    txn_id = add(service.conn, "-50.00", description="SKLEP X", day="2026-09-10")
    r = await client.post(
        f"/transactions/{txn_id}/refund", data={"amount": "", "due_on": "2001-01-01"}
    )
    assert "w przeszłości" in r.text
    assert refunds.listing(service.conn) == []


async def test_refund_page_empty_state(client: httpx.AsyncClient) -> None:
    assert "Brak oczekiwanych zwrotów" in (await client.get("/faktury/zwroty")).text


async def test_correction_on_invoices_and_refunds(
    client: httpx.AsyncClient, service: Service
) -> None:
    correction = inv(service.conn, "KOR/TEST/1/26", kind="korekta", pdf="k.pdf")
    service.conn.execute("UPDATE invoice SET corrects = 'FV/TEST/9/26'")
    page = (await client.get("/faktury")).text
    assert "korekta do FV/TEST/9/26" in page
    with ledger.transaction(service.conn):
        assert refunds.from_corrections(service.conn, date(2026, 9, 15)) == 1
    (row,) = refunds.listing(service.conn)
    assert row.txn_id is None
    for status in ("open", "closed"):
        service.conn.execute("UPDATE refund_expect SET status = ?", (status,))
        page = (await client.get("/faktury/zwroty")).text
        assert "z korekty" in page
        assert f'href="{INGRESS}/faktury/{correction}/pdf"' in page


async def test_plain_invoice_has_no_correction_label(
    client: httpx.AsyncClient, service: Service
) -> None:
    inv(service.conn)
    assert "korekta" not in (await client.get("/faktury")).text


async def test_csv_import_runs_extras(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Po imporcie CSV zwroty i gwarancje nie czekają na synchronizację, a dopasowanie
    wyprzedza `refresh` (to on wysyła pushe o zaległych zwrotach)."""
    calls: list[str] = []

    async def refresh() -> None:
        calls.append("refresh")

    monkeypatch.setattr(service, "link_extras", lambda: calls.append("extras"))
    monkeypatch.setattr(service, "refresh", refresh)
    data = (FIXTURES / "millenet_sample.csv").read_bytes()
    r = await client.post("/import", files={"file": ("h.csv", data)})
    assert r.status_code == 303
    assert calls[:2] == ["extras", "refresh"]


async def test_matched_section_and_overdue_mark(
    client: httpx.AsyncClient, service: Service
) -> None:
    conn = service.conn
    today = service.now().date()
    inflow = add(conn, "50.00", day="2026-09-02", merchant="Sklep Y")
    for status, matched in (("matched", inflow), ("open", None)):
        conn.execute(
            "INSERT INTO refund_expect (seller, amount, currency, created_on, due_on, source, "
            "status, matched_txn_id) VALUES ('Sklep Y', '50.00', 'PLN', '2026-09-01', ?, "
            "'manual', ?, ?)",
            ((today - timedelta(days=1)).isoformat(), status, matched),
        )
    page = (await client.get("/faktury/zwroty")).text
    assert f'href="{INGRESS}/transactions?date_from=2026-09-02&amp;date_to=2026-09-02"' in page
    assert '<span class="neg">po terminie</span>' in page


async def test_refund_matched_at_once_is_shown(client: httpx.AsyncClient, service: Service) -> None:
    conn = service.conn
    day = service.now().date().isoformat()
    spent = add(conn, "-50.00", day=day, merchant="Sklep Omega")
    add(conn, "50.00", day=day, merchant="Sklep Omega")
    r = await client.post(f"/transactions/{spent}/refund", data={"amount": "", "due_on": ""})
    assert "dopasowany" in r.text


async def test_post_runs_extras_get_does_not(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(service, "link_extras", lambda: calls.append(True))
    await client.get("/faktury/zwroty")
    assert calls == []
    await client.post("/faktury/zwroty/999/close")
    assert calls == [True]
