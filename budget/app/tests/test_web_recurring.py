"""Panel M5b E1: dzwonek (centrum powiadomień), ekran Cykliczne, encja `sensor.budget_inbox`."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from budget import forecast, ha_publisher, inbox, loan, sessions
from budget.categorize.rules import Conditions, TextCondition
from budget.eb_models import SessionResponse
from budget.recurring import series as S
from budget.service import Service
from budget.snapshot import Snapshot
from budget.storage.db import kv_set, now_iso

from .test_categorize_engine import add
from .test_web import INGRESS, _client

__all__ = ["service"]
from .test_web import service

NOW = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(service) as c:
        yield c


def _account(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO account (id, kind, currency, display_name, created_at) "
        "VALUES (1, 'current', 'PLN', 'Rachunek', ?)",
        (now_iso(),),
    )


def _subscription(conn: sqlite3.Connection, name: str = "Qwertyflix Sp") -> None:
    today = date.today()
    pay_day = min(today.day, 28)  # dzień dzisiejszy: seria nie jest spóźniona o dni w miesiącu
    for back in range(4, 0, -1):
        y, m = divmod(today.year * 12 + today.month - 1 - back, 12)
        add(
            conn,
            "-43.00",
            "transfer_out",
            f"Abonament {back}",
            name,
            day=f"{y}-{m + 1:02}-{pay_day:02}",
        )


def _failing_bank(conn: sqlite3.Connection) -> None:
    """Aktywna sesja banku z jedną porażką synchronizacji (karta „Nieudane synchronizacje”)."""
    data = json.loads((Path(__file__).parent / "fixtures" / "eb_mock_session.json").read_text())
    data["valid_until"] = "2027-12-31T00:00:00+00:00"
    sessions.store_session(conn, SessionResponse.from_api(data))
    kv_set(conn, "sync_bank_failures", {data["aspsp"]["name"]: 1})


def test_inbox_items(service: Service) -> None:
    conn = service.conn
    _account(conn)
    memo = inbox.BalanceMemo()
    assert inbox.items(Snapshot(conn), NOW, memo) == []
    add(conn, "-10.00", "card", "Coś X", day="2026-10-02")
    add(conn, "-12.00", "card", "Coś Y", day="2026-09-30")
    add(conn, "-14.00", "card", "Coś Z", day="2026-08-30")  # dwa miesiące wstecz — nie
    _failing_bank(conn)
    found = inbox.items(Snapshot(conn), NOW, memo)
    kinds = [(i.kind, i.count, i.link) for i in found]
    assert kinds[0] == ("sync_failures:Mock ASPSP", 1, "/status")  # błędy na górze
    assert ("uncategorized", 1, "/review?month=2026-10") in kinds
    assert ("uncategorized", 1, "/review?month=2026-09") in kinds
    assert len(found) == 3
    S.insert(
        conn,
        name="X",
        direction="out",
        cadence="M",
        conditions=Conditions(kind="loan", direction="out"),
        expected=Decimal("1"),
        tolerance=Decimal("0"),
        anchor_day=1,
        status="proposed",
        origin="detected",
        key="k",
    )
    assert any(i.kind == "series_proposed" for i in inbox.items(Snapshot(conn), NOW, memo))


def test_inbox_entity() -> None:
    items = [inbox.Item("uncategorized", "Bez kategorii — październik 2026", 3, "/review")]
    e = ha_publisher.inbox_entity(items)
    assert e.key == "inbox" and e.state == "1"
    assert e.attributes["items"][0] == {
        "kind": "uncategorized",
        "title": "Bez kategorii — październik 2026",
        "count": 3,
        "severity": "info",
    }
    _, payload = e.discovery()
    assert payload["default_entity_id"] == "sensor.budget_inbox"


async def test_bell_and_inbox_page(client: httpx.AsyncClient, service: Service) -> None:
    page = (await client.get("/")).text
    assert f'href="{INGRESS}/inbox"' in page and 'aria-label="Do decyzji: 0"' in page
    assert f'href="{INGRESS}/recurring"' in page
    assert "Nic nie czeka na decyzję" in (await client.get("/inbox")).text
    _account(service.conn)
    add(service.conn, "-10.00", "card", "Coś X", day=date.today().isoformat())
    page = (await client.get("/inbox")).text
    assert 'aria-label="Do decyzji: 1"' in page and "Bez kategorii" in page
    assert f'href="{INGRESS}/review?month={date.today():%Y-%m}"' in page


async def test_recurring_flow(client: httpx.AsyncClient, service: Service) -> None:
    conn = service.conn
    _account(conn)
    _subscription(conn)
    assert "Brak potwierdzonych serii" in (await client.get("/recurring")).text

    r = await client.post("/recurring/detect")
    assert r.status_code == 303 and r.headers["location"] == f"{INGRESS}/recurring"
    page = (await client.get("/recurring")).text
    assert "Nowe propozycje: 1." in page
    assert "Propozycje do potwierdzenia (1)" in page and "Qwertyflix Sp" in page
    assert "co miesiąc" in page and "4 wystąpień" in page
    [s] = S.all_series(conn)
    assert "Nowe płatności cykliczne" in (await client.get("/inbox")).text

    # edycja i potwierdzenie z formularza serii
    page = (await client.get(f"/recurring/{s.id}")).text
    assert f'action="{INGRESS}/recurring/{s.id}/save"' in page and "Zapisz i potwierdź" in page
    assert "Transakcje serii (4)" in page
    form = {
        "name": "Film",
        "cadence": "M",
        "expected_amount": "45,00",
        "tolerance": "5",
        "field_0": "merchant",
        "op_0": "equals",
        "value_0": s.conditions.text[0].value,
        "direction": "out",
        "confirm": "1",
    }
    r = await client.post(f"/recurring/{s.id}/save", data=form)
    assert r.status_code == 303
    page = (await client.get("/recurring")).text
    assert "Seria „Film” potwierdzona." in page and "Aktywne serie (1)" in page
    s = S.get(conn, s.id)
    assert s.status == "active" and str(s.expected_amount) == "45.00"
    assert "Nowe płatności cykliczne" not in (await client.get("/inbox")).text

    # błąd walidacji wraca na formularz
    r = await client.post(f"/recurring/{s.id}/save", data={**form, "direction": ""})
    assert r.headers["location"] == f"{INGRESS}/recurring/{s.id}"
    assert "kierunek" in (await client.get(f"/recurring/{s.id}")).text

    # zakończ / przywróć
    await client.post(f"/recurring/{s.id}/status", data={"action": "end"})
    page = (await client.get("/recurring")).text
    assert "Seria „Film” zakończona." in page and "Zakończone (1)" in page
    await client.post(f"/recurring/{s.id}/status", data={"action": "restore"})
    assert S.get(conn, s.id).status == "active"
    await client.post(f"/recurring/{s.id}/status", data={"action": "reject"})
    assert "jest aktywna" in (await client.get("/recurring")).text


async def test_reject_proposal(client: httpx.AsyncClient, service: Service) -> None:
    conn = service.conn
    _account(conn)
    _subscription(conn)
    service.detect_series()
    [s] = S.all_series(conn)
    r = await client.post(f"/recurring/{s.id}/status", data={"action": "reject"})
    assert r.status_code == 303
    page = (await client.get("/recurring")).text
    assert "nie będzie proponowana ponownie" in page and "Odrzucone propozycje: 1" in page
    assert service.detect_series() == []
    r = await client.get(f"/recurring/{s.id}")
    assert r.status_code == 303  # odrzuconej nie edytujemy
    assert (await client.post("/recurring/999/status", data={"action": "x"})).status_code == 303


async def test_this_month_section(client: httpx.AsyncClient, service: Service) -> None:
    conn = service.conn
    _account(conn)
    today = service.now().date()
    add(conn, "-43.00", "transfer_out", "Abonament", "Qwertyflix Sp", day=today.isoformat())
    S.insert(
        conn,
        name="Qwertyflix",
        direction="out",
        cadence="M",
        conditions=Conditions(
            text=(TextCondition("merchant", "equals", "Qwertyflix Sp"),), direction="out"
        ),
        expected=Decimal("43"),
        tolerance=Decimal("5"),
        anchor_day=today.day,
        status="active",
        origin="manual",
        key=None,
    )
    S.insert(
        conn,
        name="Czynsz wymyślony",
        direction="out",
        cadence="M",
        conditions=Conditions(
            text=(TextCondition("merchant", "equals", "Nikt Taki"),), direction="out"
        ),
        expected=Decimal("1000"),
        tolerance=Decimal("5"),
        anchor_day=min(today.day + 10, 28) if today.day < 18 else 28,
        status="active",
        origin="manual",
        key=None,
    )
    budget = (await client.get("/budget")).text
    assert "Cykliczne: zapłacone" in budget and "jeszcze zejdzie" in budget
    page = (await client.get("/recurring")).text
    assert "Ten miesiąc" in page and "zapłacone" in page and "Qwertyflix" in page
    assert "Jeszcze zejdzie" in page
    assert "Ten miesiąc" in (await client.get("/recurring?month=2020-01")).text


async def test_manual_series_from_transaction(client: httpx.AsyncClient, service: Service) -> None:
    conn = service.conn
    _account(conn)
    today = service.now().date()
    tid = add(conn, "-43.00", "transfer_out", "Abonament", "Qwertyflix Sp", day=today.isoformat())
    page = (await client.get("/transactions")).text
    assert f'href="{INGRESS}/recurring/new?txn={tid}"' in page and "to się powtarza" in page

    form = (await client.get(f"/recurring/new?txn={tid}")).text
    assert "Nowa płatność cykliczna" in form and 'value="Qwertyflix Sp"' in form
    assert (
        f'action="{INGRESS}/recurring/new"' in form
        and f'name="anchor_day" value="{today.day}"' in form
    )

    data = {
        "name": "Qwertyflix",
        "cadence": "M",
        "expected_amount": "43,00",
        "tolerance": "5",
        "anchor_day": str(today.day),
        "field_0": "merchant",
        "op_0": "equals",
        "value_0": "Qwertyflix Sp",
        "direction": "out",
    }
    pre = (await client.post("/recurring/new/preview", data=data)).text
    assert "obejmie 1 transakcję" in pre
    bad = (await client.post("/recurring/new/preview", data={**data, "expected_amount": "0"})).text
    assert "kwotę większą od zera" in bad

    r = await client.post("/recurring/new", data=data)
    assert r.status_code == 303
    [s] = S.all_series(conn)
    assert (s.status, s.origin, s.anchor_day) == ("active", "manual", today.day)
    assert s.group_key == S.group_key("Qwertyflix Sp", "out")
    assert r.headers["location"] == f"{INGRESS}/recurring/{s.id}"

    page = (await client.get("/transactions")).text
    assert "cykliczna: Qwertyflix" in page and "to się powtarza" not in page
    assert "zapłacone" in (await client.get("/recurring")).text

    r = await client.post("/recurring/new", data={**data, "name": ""})
    assert "Podaj nazwę" in (await client.get(r.headers["location"].removeprefix(INGRESS))).text
    assert len(S.all_series(conn)) == 1


async def test_series_changes_cards_and_decisions(
    client: httpx.AsyncClient, service: Service
) -> None:
    conn = service.conn
    _account(conn)
    today = service.now().date()
    day = min(today.day, 28)
    start = today.replace(day=1)
    for back, amount in ((2, "-43.00"), (1, "-80.00")):
        y, m = divmod(start.year * 12 + start.month - 1 - back, 12)
        add(
            conn,
            amount,
            "transfer_out",
            "Abonament",
            "Qwertyflix Sp",
            day=f"{y}-{m + 1:02}-{day:02}",
        )
    sid = S.insert(
        conn,
        name="Qwertyflix",
        direction="out",
        cadence="M",
        conditions=Conditions(
            text=(TextCondition("merchant", "equals", "Qwertyflix Sp"),), direction="out"
        ),
        expected=Decimal("43"),
        tolerance=Decimal("5"),
        anchor_day=today.day,
        status="active",
        origin="manual",
        key=None,
    )
    page = (await client.get("/recurring")).text
    assert 'id="changes"' in page and "Zmiany (1)" in page and "inna kwota" in page
    assert "zapłacono 80.00 zamiast 43.00" in page and "Przyjmij nową" in page
    cards = inbox.items(service.snapshot, service.now(), inbox.BalanceMemo())
    assert [(i.kind, i.count, i.link) for i in cards if i.kind.startswith("series_")] == [
        ("series_amount", 1, "/recurring#changes")
    ]

    # zła kombinacja rodzaju i akcji nic nie zmienia
    r = await client.post(f"/recurring/{sid}/change", data={"kind": "late", "action": "once"})
    assert r.status_code == 303 and r.headers["location"].endswith("/recurring#changes")
    assert "Zmiany (1)" in (await client.get("/recurring")).text

    # „jednorazowo” chowa kartę, ale nie zmienia kwoty serii
    prev = f"{start.year - (start.month == 1)}-{(start.month - 2) % 12 + 1:02}"
    r = await client.post(
        f"/recurring/{sid}/change", data={"kind": "amount", "period": prev, "action": "once"}
    )
    assert r.status_code == 303
    assert "Zmiany (" not in (await client.get("/recurring")).text
    assert S.get(conn, sid).expected_amount == Decimal("43.00")

    # „przyjmij nową” (po cofnięciu decyzji) ustawia kwotę z transakcji
    conn.execute("DELETE FROM series_ack")
    r = await client.post(
        f"/recurring/{sid}/change", data={"kind": "amount", "period": prev, "action": "accept"}
    )
    assert r.status_code == 303
    assert S.get(conn, sid).expected_amount == Decimal("80.00")
    assert "Zmiany (" not in (await client.get("/recurring")).text


async def test_loan_series_amount_card_has_no_accept(
    client: httpx.AsyncClient, service: Service
) -> None:
    conn = service.conn
    _account(conn)
    today = service.now().date()
    prev = (today.replace(day=1) - timedelta(days=1)).replace(day=min(today.day, 28))
    add(conn, "-80.00", "transfer_out", "Rata", "Bank X", day=prev.isoformat())
    sid = S.insert(
        conn, name="Rata", direction="out", cadence="M",
        conditions=Conditions(
            text=(TextCondition("merchant", "equals", "Bank X"),), direction="out"
        ),
        expected=Decimal("43"), tolerance=Decimal("5"), anchor_day=prev.day, status="active",
        origin="manual", key=None,
    )  # fmt: skip
    assert "Przyjmij nową" in (await client.get("/recurring")).text
    lid = loan.save(
        conn, loan_id=None, name="Dom", principal="100000", principal_date="2099-01-21",
        reference_rate="4", margin="2", installment_kind="equal",
        last_payment_date="2100-01-20", payment_day="20",
    )  # fmt: skip
    loan.set_series(conn, lid, sid)
    page = (await client.get("/recurring")).text
    assert "inna kwota" in page and "Jednorazowo" in page and "Przyjmij nową" not in page
    loan.archive(conn, lid)
    assert "Przyjmij nową" in (await client.get("/recurring")).text


async def test_mark_series_as_my_payday(client: httpx.AsyncClient, service: Service) -> None:
    conn = service.conn
    _account(conn)

    def new(name: str, direction: str, status: str = "active") -> int:
        return S.insert(
            conn,
            name=name,
            direction=direction,
            cadence="M",
            conditions=Conditions(
                text=(TextCondition("merchant", "equals", name),), direction=direction
            ),
            expected=Decimal("100"),
            tolerance=Decimal("5"),
            anchor_day=24,
            status=status,
            origin="manual",
            key=None,
        )

    pay, out, ended = new("Pensja", "in"), new("Czynsz", "out"), new("Stara", "in", "ended")
    assert "To moja wypłata" in (await client.get(f"/recurring/{pay}")).text
    assert "To moja wypłata" not in (await client.get(f"/recurring/{out}")).text
    await client.post(f"/recurring/{pay}/payday", data={"on": "1"})
    assert forecast.payday_series_id(conn) == pay
    assert (
        "checked" in (await client.get(f"/recurring/{pay}")).text.split("To moja wypłata")[0][-60:]
    )
    for bad in (out, ended):  # tylko aktywna seria wpływów
        await client.post(f"/recurring/{bad}/payday", data={"on": "1"})
        assert forecast.payday_series_id(conn) == pay
    await client.post(
        f"/recurring/{out}/payday", data={}
    )  # odznaczenie cudzej serii nic nie zmienia
    assert forecast.payday_series_id(conn) == pay
    await client.post(f"/recurring/{pay}/payday", data={})
    assert forecast.payday_series_id(conn) is None


async def test_due_day_and_start_month_in_series_forms(
    client: httpx.AsyncClient, service: Service
) -> None:
    conn = service.conn
    _account(conn)
    tid = add(conn, "-43.00", "transfer_out", "Rata", "Bank Wymyslony", day="2026-09-10")
    page = (await client.get(f"/recurring/new?txn={tid}")).text
    assert "Dzień terminu" in page and "Terminy od miesiąca" in page
    assert 'type="month" name="start_month" value=""' in page
    form = {
        "name": "Rata",
        "cadence": "M",
        "expected_amount": "43",
        "tolerance": "5",
        "field_0": "counterparty_name",
        "op_0": "equals",
        "value_0": "Bank Wymyslony",
        "direction": "out",
        "anchor_day": "5",
        "start_month": "2027-01",
    }
    r = await client.post("/recurring/new", data=form)
    assert r.status_code == 303
    (s,) = S.all_series(conn)
    assert (s.anchor_day, s.start_month) == (5, date(2027, 1, 1))
    page = (await client.get(f"/recurring/{s.id}")).text
    assert 'name="anchor_day" value="5"' in page and 'name="start_month" value="2027-01"' in page

    await client.post(f"/recurring/{s.id}/save", data={**form, "anchor_day": "31"})
    assert S.get(conn, s.id).anchor_day == 31
    for bad in ({"anchor_day": "32"}, {"anchor_day": "x"}, {"start_month": "2027-13"}):
        r = await client.post(f"/recurring/{s.id}/save", data={**form, **bad})
        assert r.headers["location"] == f"{INGRESS}/recurring/{s.id}"
        assert (S.get(conn, s.id).anchor_day, S.get(conn, s.id).start_month) == (
            31,
            date(2027, 1, 1),
        )
    # formularz bez tych pól (stara strona) niczego nie czyści
    old = {k: v for k, v in form.items() if k not in ("anchor_day", "start_month")}
    await client.post(f"/recurring/{s.id}/save", data=old)
    assert (S.get(conn, s.id).anchor_day, S.get(conn, s.id).start_month) == (31, date(2027, 1, 1))
    await client.post(f"/recurring/{s.id}/save", data={**form, "start_month": ""})
    assert S.get(conn, s.id).start_month is None
