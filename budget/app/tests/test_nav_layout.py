"""M28/E6: zakładki u góry — kolejność w grupach, ukrywanie, przypięte domek i Transakcje."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import AsyncIterator

import httpx
import pytest

from budget import nav_layout as N
from budget.service import Service
from budget.storage import db

from .test_categorize_engine import conn
from .test_web import _client, service

__all__ = ["conn", "service"]


def _keys(conn: sqlite3.Connection) -> list[str]:
    return [t.key for t in N.layout.load(conn)]


def test_default_is_all_tabs_with_home_first(conn: sqlite3.Connection) -> None:
    assert _keys(conn) == list(N.TABS) and _keys(conn)[:2] == ["home", "transactions"]


def test_home_and_transactions_are_pinned(conn: sqlite3.Connection) -> None:
    N.layout.move(conn, "home", 1)
    N.layout.toggle(conn, "home")
    N.layout.move(conn, "budget", -1)  # Budżet jest pierwszy w swojej grupie: nic
    assert _keys(conn)[:3] == ["home", "transactions", "budget"]
    assert not any(t.hidden for t in N.layout.load(conn))


def test_move_toggle_reset(conn: sqlite3.Connection) -> None:
    N.layout.move(conn, "ask", -1)  # Zapytaj za Rok w liczbach, w grupie Analizy
    assert _keys(conn)[11:14] == ["year", "ask", "recap"]
    N.layout.toggle(conn, "card")
    assert [t.key for t in N.layout.load(conn) if t.hidden] == ["card"]
    N.layout.reset(conn)
    assert _keys(conn) == list(N.TABS)


def test_move_stays_inside_group(conn: sqlite3.Connection) -> None:
    N.layout.move(conn, "loan", -1)  # Kredyt przed Oszczędności, obie w Majątku
    assert _keys(conn)[7:10] == ["networth", "loan", "piggy"]
    N.layout.move(conn, "networth", -1)  # brzeg grupy: poprzednik to Faktury z Budżetu
    N.layout.move(conn, "invest", 1)  # brzeg grupy: następnik to Rok z Analizy
    assert _keys(conn)[7:11] == ["networth", "loan", "piggy", "invest"]


def test_old_flat_save_keeps_only_hidden(conn: sqlite3.Connection) -> None:
    db.kv_set(conn, N.KEY, {"order": ["ask", "year"], "hidden": ["card", "home"]})
    assert _keys(conn) == list(N.TABS)
    assert [t.key for t in N.layout.load(conn) if t.hidden] == ["card"]


def test_v2_save_home_not_first_is_still_first(conn: sqlite3.Connection) -> None:
    db.kv_set(conn, N.KEY, {"v": 2, "order": ["loan", "home"], "hidden": ["home"]})
    keys = _keys(conn)
    assert keys[:2] == ["home", "transactions"] and not N.layout.load(conn)[0].hidden


def test_groups_split_pinned_and_skip_empty(conn: sqlite3.Connection) -> None:
    plain, grouped = N.groups(N.layout.load(conn))
    assert [t.key for t in plain] == ["home", "transactions"]
    assert list(grouped) == ["Budżet", "Majątek", "Analizy"]
    for key in ("year", "recap", "ask"):
        N.layout.toggle(conn, key)
    visible = [t for t in N.layout.load(conn) if not t.hidden]
    assert "Analizy" not in N.groups(visible)[1]


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(service) as c:
        yield c


def _nav(page: str) -> list[str]:
    nav = page.split("<nav", 1)[1].split("</nav>", 1)[0]
    return re.findall(r">([^<]+)</a>", nav)


async def test_nav_follows_saved_order_and_hides(client: httpx.AsyncClient) -> None:
    page = (await client.get("/")).text
    assert _nav(page)[:3] == ["Transakcje", "Budżet", "Wydatki"]
    assert 'aria-label="Podsumowanie"' in page
    await client.post("/tabs/move", data={"key": "loan", "delta": "-1"})
    await client.post("/tabs/toggle", data={"key": "budget"})
    names = _nav((await client.get("/loan")).text)
    assert names.index("Kredyt") < names.index("Oszczędności") and "Budżet" not in names
    assert (await client.get("/budget")).status_code == 200  # ukryta nadal działa z URL
    await client.post("/tabs/reset")
    assert "Budżet" in _nav((await client.get("/")).text)


async def test_active_group_and_page_are_marked(client: httpx.AsyncClient) -> None:
    page = (await client.get("/spending")).text
    assert '<details class="grp on" name="top-menu">' in page
    assert re.search(r'<a href="[^"]*/spending" class="on">Wydatki</a>', page)
    assert '<details class="grp" name="top-menu">' in page  # pozostałe grupy bez podświetlenia


async def test_empty_group_disappears_from_bar(client: httpx.AsyncClient) -> None:
    for key in ("year", "recap", "ask"):
        await client.post("/tabs/toggle", data={"key": key})
    assert "Analizy" not in (await client.get("/")).text.split("<nav", 1)[1].split("</nav>", 1)[0]


async def test_tabs_page_and_htmx_partial(client: httpx.AsyncClient) -> None:
    page = (await client.get("/tabs")).text
    assert 'id="layout"' in page and "zawsze na pasku" in page and "/tabs/move" in page
    assert "<h3" in page and ">Budżet<" in page and ">Majątek<" in page and ">Analizy<" in page
    r = await client.post("/tabs/toggle", data={"key": "ask"}, headers={"hx-request": "true"})
    assert r.status_code == 200 and "<nav" not in r.text and "(ukryty)" in r.text
    assert (await client.post("/tabs/toggle", data={"key": "x"})).status_code == 400
    assert (await client.post("/tabs/move", data={"key": "ask", "delta": "2"})).status_code == 400
