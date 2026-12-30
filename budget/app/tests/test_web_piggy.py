"""Panel M10 E1: ekran „Skarbonki” i przypisanie wydatku do skarbonki."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from budget import promo_track, promo_watch, promo_watch_velo
from budget.service import Service
from budget.storage import db
from budget.storage.db import now_iso

from .test_categorize_engine import add
from .test_web import INGRESS, _client

__all__ = ["service"]
from .test_web import service

NUMBER = "11 2222 3333 4444 5555 6666 7777"  # fikcyjny
NEW = {"name": "Wakacje", "account_number": NUMBER, "target": "1200", "due_date": "2099-01-15"}


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    service.conn.execute(
        "INSERT INTO account (id, kind, currency, created_at) VALUES (1, 'current', 'PLN', ?)",
        (now_iso(),),
    )
    async with _client(service) as c:
        yield c


async def test_create_shows_masked_number(client: httpx.AsyncClient) -> None:
    page = (await client.get("/piggy")).text
    assert "Nowa skarbonka" in page and f'href="{INGRESS}/piggy"' in page
    r = await client.post("/piggy", data=NEW)
    assert r.status_code == 303
    page = (await client.get("/piggy")).text
    assert "Wakacje" in page and "PL** **** … 7777" in page
    assert "22223333" not in page.replace(" ", "")  # pełny numer nie trafia do panelu


async def test_bad_number_is_an_error(client: httpx.AsyncClient) -> None:
    await client.post("/piggy", data={**NEW, "account_number": "123"})
    assert "26 cyfr" in (await client.get("/piggy")).text


async def test_edit_keeps_number_when_left_empty(
    client: httpx.AsyncClient, service: Service
) -> None:
    await client.post("/piggy", data=NEW)
    await client.post("/piggy/1", data={**NEW, "name": "Urlop", "account_number": ""})
    row = service.conn.execute("SELECT name, account_number FROM piggy").fetchone()
    assert tuple(row) == ("Urlop", "11222233334444555566667777")


async def test_assign_expense_from_transactions(
    client: httpx.AsyncClient, service: Service
) -> None:
    await client.post("/piggy", data=NEW)
    txn = add(service.conn, "-300.00", "card", "HOTEL", "HOTEL X")
    assert 'class="piggy-pick"' in (await client.get("/transactions")).text
    r = await client.post(f"/transactions/{txn}/piggy", data={"piggy_id": "1"})
    assert "selected>ze skarbonki: Wakacje" in r.text
    assert "Wydane ze skarbonki: 300,00" in (await client.get("/piggy")).text


async def test_recurring_marks_series_with_piggy(
    client: httpx.AsyncClient, service: Service
) -> None:
    from .test_flex import serie

    with_piggy, without = serie(service.conn, "f1", "40"), serie(service.conn, "f2", "50")
    await client.post(
        "/piggy", data={"name": "Wakacje", "account_number": NUMBER, "series_id": str(with_piggy)}
    )
    page = (await client.get("/recurring")).text
    assert page.count("Skarbonka: Wakacje") == 1
    assert f'href="{INGRESS}/piggy#piggy-' in page
    assert f"/recurring/{without}" in page  # druga seria jest na liście, bez znacznika


async def test_savings_account_balance_and_masked_number(
    client: httpx.AsyncClient, service: Service
) -> None:
    form = {
        "name": "Oszczędnościowe",
        "account_number": NUMBER,
        "opening_balance": "1000",
        "opening_date": "2026-09-01",
    }
    assert (await client.post("/savings", data=form)).status_code == 303
    add(
        service.conn,
        "-250",
        "transfer_out",
        "wpłata",
        "JA",
        day="2026-09-10",
        counterparty_account="PL" + NUMBER.replace(" ", ""),
    )
    page = (await client.get("/piggy")).text
    assert "Oszczędnościowe" in page and "PL** **** … 7777" in page
    assert "1\u202f250,00" in page
    assert "22223333" not in page.replace(" ", "")
    await client.post("/savings/1/archive")
    assert "PL** **** … 7777" not in (await client.get("/piggy")).text


async def test_savings_page_shows_interest_and_promo(client: httpx.AsyncClient) -> None:
    form = {
        "name": "Oszczędnościowe",
        "account_number": NUMBER,
        "opening_balance": "10000",
        "opening_date": "2026-01-01",
        "base_rate": "3,65",
        "promo_rate": "6",
        "promo_limit": "5000",
        "promo_until": "2099-01-31",
    }
    assert (await client.post("/savings", data=form)).status_code == 303
    page = (await client.get("/piggy")).text
    assert "Odsetki (szac., netto)" in page and "Promocja" in page and "limit" in page
    bad = await client.post("/savings", data={**form, "name": "Inne", "promo_until": ""})
    assert bad.status_code == 303
    assert "datę końca promocji" in (await client.get("/piggy")).text


async def test_savings_rate_on_screen_and_home_tile(
    client: httpx.AsyncClient, service: Service
) -> None:
    month = service.now().strftime("%Y-%m")
    form = {
        "name": "Oszczędnościowe",
        "account_number": NUMBER,
        "opening_balance": "1000",
        "opening_date": f"{month}-01",
    }
    await client.post("/savings", data=form)
    add(service.conn, "4000", "transfer_in", "wypłata", "PRACODAWCA", day=f"{month}-02")
    add(
        service.conn,
        "-1000",
        "transfer_out",
        "wpłata",
        "JA",
        day=f"{month}-03",
        counterparty_account="PL" + NUMBER.replace(" ", ""),
    )
    page = (await client.get("/piggy")).text
    assert "Stopa oszczędności" in page and "25%" in page
    home = (await client.get("/")).text
    assert "savings-tile" in home and "Stopa w tym miesiącu" in home and "25%" in home


REGULATION = (
    "edycja 77 3. Do promocji możesz przystąpić od 11 września 2026 r. do 21 października 2026 r. "
    "4. Okres promocyjny trwa przez 91 dni od dnia. "
    "7. 4 września 2026 roku (dzień badania sald) obliczamy"
)


@respx.mock
async def test_promo_refresh_route_and_section(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = respx.get(promo_watch.URL).mock(return_value=httpx.Response(200, content=b"%PDF"))
    monkeypatch.setattr(promo_watch, "pdf_text", lambda data: REGULATION)
    await client.post("/promo/refresh")
    assert not route.called  # bez konta oszczędnościowego nic nie pobieramy
    await client.post(
        "/savings",
        data={
            "name": "Profit",
            "account_number": NUMBER,
            "opening_balance": "0",
            "opening_date": "2026-10-01",
        },
    )
    r = await client.post("/promo/refresh")
    assert r.status_code == 303 and route.call_count == 1
    page = (await client.get("/piggy")).text
    assert "Promocja Profit w Millennium" in page and "Edycja 77" in page
    assert "15.10–21.10" in page and "04.09.2026" in page


@respx.mock
async def test_promo_refresh_failure_is_shown(client: httpx.AsyncClient) -> None:
    respx.get(promo_watch.URL).mock(return_value=httpx.Response(503))
    await client.post(
        "/savings",
        data={
            "name": "Profit",
            "account_number": NUMBER,
            "opening_balance": "0",
            "opening_date": "2026-10-01",
        },
    )
    await client.post("/promo/refresh")
    page = (await client.get("/piggy")).text
    assert "Błąd odczytu regulaminu" in page and "503" in page


async def test_savings_months_expand_to_per_account_moves(
    client: httpx.AsyncClient, service: Service
) -> None:
    month = service.now().strftime("%Y-%m")
    for name, number in (("Profit", NUMBER), ("Cel roczny", "22 3333 4444 5555 6666 7777 8888")):
        await client.post(
            "/savings",
            data={
                "name": name,
                "account_number": number,
                "opening_balance": "0",
                "opening_date": f"{month}-01",
            },
        )
    for day, amount, number in (
        ("02", "-500", NUMBER),
        ("03", "-200", "22333344445555666677778888"),
    ):
        add(
            service.conn,
            amount,
            "transfer_out",
            "wpłata",
            "JA",
            day=f"{month}-{day}",
            counterparty_account="PL" + number.replace(" ", ""),
        )
    page = (await client.get("/piggy")).text
    assert '<ul class="cats">' in page and "<details>" in page
    assert "Profit" in page and "Cel roczny" in page
    assert f"02.{month[5:]} · wpłata" in page and f"03.{month[5:]} · wpłata" in page


async def test_activate_promo_from_account_card(client: httpx.AsyncClient) -> None:
    await client.post(
        "/savings",
        data={
            "name": "Profit",
            "account_number": NUMBER,
            "opening_balance": "0",
            "opening_date": "2026-10-01",
        },
    )
    assert "Aktywuj promocję" in (await client.get("/piggy")).text
    r = await client.post(
        "/savings/1/promo",
        data={
            "new_funds": "40000",
            "start": "2026-10-20",
            "promo_rate": "5,25",
            "base_rate": "0,5",
        },
    )
    assert r.status_code == 303
    page = (await client.get("/piggy")).text
    assert "5.25%" in page and "limit" in page and "18.01.2027" in page
    await client.post(
        "/savings/1/promo",
        data={"new_funds": "999999", "start": "2026-10-20", "promo_rate": "5,25"},
    )
    assert "do 200 000" in (await client.get("/piggy")).text


async def test_parking_form_and_transfer_label(client: httpx.AsyncClient, service: Service) -> None:
    month = service.now().strftime("%Y-%m")
    park_number = "33 4444 5555 6666 7777 8888 9999"
    base = {"opening_balance": "0", "opening_date": f"{month}-01"}
    assert 'name="parking_for"' not in (await client.get("/piggy")).text  # brak konta nadrzędnego
    await client.post("/savings", data={**base, "name": "Profit", "account_number": NUMBER})
    await client.post(
        "/savings",
        data={**base, "name": "Parking", "account_number": park_number, "parking_for": "1"},
    )
    page = (await client.get("/piggy")).text
    assert 'name="parking_for"' in page
    edit = (await client.get("/piggy?edit_savings=2")).text
    assert '<option value="1" selected>Profit</option>' in edit
    for amount, number in (("500", NUMBER), ("-500", park_number)):
        add(
            service.conn,
            amount,
            "transfer_out",
            "przenosiny",
            "JA",
            day=f"{month}-03",
            counterparty_account="PL" + number.replace(" ", ""),
        )
    page = (await client.get("/piggy")).text
    assert f"03.{month[5:]} · przeniesienie" in page and "wypłata</span>" not in page


async def test_linked_savings_shows_bank_balance(
    client: httpx.AsyncClient, service: Service
) -> None:
    service.conn.execute(
        "INSERT INTO account (id, kind, iban, currency, bank, created_at) "
        "VALUES (7, 'savings', 'PL11222233334444555566667777', 'PLN', 'Bank A', ?)",
        (now_iso(),),
    )
    service.conn.execute(
        "INSERT INTO balance_snapshot (account_id, balance_type, amount, currency, fetched_at) "
        "VALUES (7, 'ITAV', '2500.00', 'PLN', '2026-10-20T06:00:00+00:00')"
    )
    service.conn.execute(
        "INSERT INTO savings_account (name, account_number, opening_balance, opening_date, "
        "base_rate, created_at) VALUES ('Konto X', '11222233334444555566667777', '1', "
        "'2026-10-01', '3', ?)",
        (now_iso(),),
    )
    page = (await client.get("/piggy")).text
    assert "Saldo z banku, stan z 20.10" in page and "Odsetki do dopisania" in page
    edit = (await client.get("/piggy?edit_savings=1")).text
    assert 'type="hidden" name="opening_balance"' in edit


async def test_velo_account_shows_promo_card_without_profit_form(
    client: httpx.AsyncClient, service: Service
) -> None:
    conn = service.conn
    conn.execute(
        "INSERT INTO account (id, kind, iban, currency, bank, created_at) VALUES "
        "(8, 'savings', 'PL11222233334444555566667777', 'PLN', 'VeloBank', ?), "
        "(9, 'savings', 'PL99888877776666555544443333', 'PLN', 'Bank Millennium', ?)",
        (now_iso(), now_iso()),
    )
    conn.execute(
        "INSERT INTO savings_account (name, account_number, opening_balance, opening_date, "
        "base_rate, created_at) VALUES ('Konto Velo', '11222233334444555566667777', '1', "
        "'2026-10-01', '1', ?), ('Konto Millennium', '99888877776666555544443333', '1', "
        "'2026-10-01', '1', ?)",
        (now_iso(), now_iso()),
    )
    tid = promo_track.start_edition(
        conn, "VeloBank", "Nowe środki", date(2026, 10, 1), date(2027, 1, 13), 5
    )
    conn.execute("UPDATE promo_track SET status = 'active' WHERE id = ?", (tid,))
    page_html = (Path(__file__).parent / "fixtures" / "velobank_ror_oferta_2026_12.html").read_text(
        "utf8"
    )
    offer = promo_watch_velo.parse(promo_watch_velo.html_text(page_html), date(2026, 10, 22))
    db.kv_set(conn, promo_watch_velo.KEY, {"offer": offer.to_json()})

    page = (await client.get("/piggy")).text
    velo = page.split('id="savings-1"', 1)[1].split('id="savings-2"', 1)[0]
    assert "do 13.01.2027" in velo and "4.5%" in velo
    assert "Aktywuj promocję" not in velo and "/invest#promos" in velo
    millennium = page.split('id="savings-2"', 1)[1]
    assert "Aktywuj promocję" in millennium


VELO_PAGE = (Path(__file__).parent / "fixtures" / "velobank_ror_oferta_2026_12.html").read_text(
    "utf8"
)


@respx.mock
async def test_velo_section_refresh_and_ack(client: httpx.AsyncClient, service: Service) -> None:
    assert 'id="velo"' not in (await client.get("/piggy")).text  # bez konta oszczędnościowego
    await client.post(
        "/savings",
        data={
            "name": "Konto Velo",
            "account_number": NUMBER,
            "opening_balance": "0",
            "opening_date": "2026-10-01",
        },
    )
    page = (await client.get("/piggy")).text
    assert 'id="velo"' in page and "Promocja Nowe środki w VeloBanku" in page
    assert "/promo/velo/refresh" in page and "/promo/velo/ack" not in page
    respx.get(promo_watch_velo.URL).mock(return_value=httpx.Response(200, text=VELO_PAGE))
    r = await client.post("/promo/velo/refresh")
    assert r.status_code == 303
    page = (await client.get("/piggy")).text
    velo = page.split('id="velo"', 1)[1]
    assert "Edycja 12/2026" in velo and "4,5%" in velo and "/invest#promos" in velo
    assert "/promo/velo/ack" not in velo  # pierwszy odczyt = edycja bazowa
    db.kv_set(
        service.conn,
        promo_watch_velo.KEY,
        {**db.kv_get(service.conn, promo_watch_velo.KEY), "acked": "11/2026"},
    )
    assert "/promo/velo/ack" in (await client.get("/piggy")).text
    r = await client.post("/promo/velo/ack")
    assert r.status_code == 303
    assert "/promo/velo/ack" not in (await client.get("/piggy")).text


@respx.mock
async def test_velo_refresh_failure_is_shown(client: httpx.AsyncClient) -> None:
    await client.post(
        "/savings",
        data={
            "name": "Konto Velo",
            "account_number": NUMBER,
            "opening_balance": "0",
            "opening_date": "2026-10-01",
        },
    )
    respx.get(promo_watch_velo.URL).mock(return_value=httpx.Response(503))
    await client.post("/promo/velo/refresh")
    velo = (await client.get("/piggy")).text.split('id="velo"', 1)[1]
    assert "Błąd odczytu regulaminu" in velo and "503" in velo


async def test_savings_interest_form_and_entry(client: httpx.AsyncClient, service: Service) -> None:
    form = {
        "name": "Konto A",
        "account_number": NUMBER,
        "opening_balance": "1000",
        "opening_date": "2026-01-01",
        "base_rate": "3",
    }
    assert (await client.post("/savings", data=form)).status_code == 303
    page = (await client.get("/piggy")).text
    assert "Odsetki dopisane przez bank" in page and "Brak wpisów" in page
    prev = f"{service.now().date().replace(day=1) - timedelta(days=1):%Y-%m}"
    r = await client.post("/savings/1/interest", data={"month": prev, "amount": "12,34"})
    assert r.status_code == 303
    page = (await client.get("/piggy")).text
    assert "12,34" in page and "Brak wpisów" not in page
    assert (await client.post("/savings/1/interest/1/delete")).status_code == 303
    assert "Brak wpisów" in (await client.get("/piggy")).text
    await client.post("/savings/1/interest", data={"month": "2999-01", "amount": "1"})
    assert "jeszcze nie nastąpiła" in (await client.get("/piggy")).text


async def test_linked_savings_has_no_interest_form(
    client: httpx.AsyncClient, service: Service
) -> None:
    service.conn.execute(
        "INSERT INTO account (kind, iban, currency, bank, created_at) "
        "VALUES ('savings', ?, 'PLN', 'Bank A', '2026-01-01')",
        ("PL" + NUMBER.replace(" ", ""),),
    )
    aid = int(service.conn.execute("SELECT max(id) FROM account").fetchone()[0])
    service.conn.execute(
        "INSERT INTO balance_snapshot (account_id, balance_type, amount, currency, fetched_at) "
        "VALUES (?, 'ITAV', '100.00', 'PLN', '2026-10-20T06:00:00+00:00')",
        (aid,),
    )
    form = {
        "name": "Konto A",
        "account_number": NUMBER,
        "opening_balance": "1000",
        "opening_date": "2026-01-01",
    }
    await client.post("/savings", data=form)
    page = (await client.get("/piggy")).text
    assert "Konto A" in page and "Odsetki dopisane przez bank" not in page


async def test_bank_linked_account_shows_no_zero_interest(
    client: httpx.AsyncClient, service: Service
) -> None:
    conn = service.conn
    form = {
        "name": "Profit",
        "account_number": NUMBER,
        "opening_balance": "0",
        "opening_date": "2026-09-01",
        "base_rate": "3",
    }
    assert (await client.post("/savings", data=form)).status_code == 303
    conn.execute(
        "INSERT INTO account (id, kind, iban, currency, created_at) "
        "VALUES (5, 'savings', ?, 'PLN', ?)",
        ("PL" + NUMBER.replace(" ", ""), now_iso()),
    )
    conn.execute(
        "INSERT INTO balance_snapshot (account_id, balance_type, amount, currency, fetched_at) "
        "VALUES (5, 'ITAV', '1000.00', 'PLN', ?)",
        (now_iso(),),
    )
    page = (await client.get("/piggy")).text
    assert "Saldo z banku" in page
    assert "Odsetki (szac., netto)" not in page


async def test_piggy_balance_says_what_it_counts(client: httpx.AsyncClient) -> None:
    await client.post("/piggy", data=NEW)
    page = (await client.get("/piggy")).text
    assert "saldo początkowe i przelewy na konto-cel" in page
