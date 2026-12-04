"""Archiwum faktur (M38 E4): wyszukiwarka na `/faktury` i pozycje w szczegółach."""

from __future__ import annotations

import sqlite3

import httpx
import pytest

from budget.service import Service

from .test_invoice_link import _results, client, conn, inv, service
from .test_web import INGRESS

__all__ = ["client", "conn", "service"]

A = "FV/TEST/1001/26"  # źródło poczta, sprzedawca Testex, dwie pozycje
B = "FV/TEST/2002/26"  # źródło mpwik, jedna pozycja
C = "FV/TEST/3003/26"  # źródło inne, bez pozycji


def add_items(conn: sqlite3.Connection, invoice_id: int, *pairs: tuple[str, str]) -> None:
    conn.executemany(
        "INSERT INTO invoice_item (invoice_id, position, name, amount) VALUES (?, ?, ?, ?)",
        [(invoice_id, pos, name, amount) for pos, (name, amount) in enumerate(pairs)],
    )


def seed(conn: sqlite3.Connection) -> None:
    a = inv(conn, A, "100.00", source="poczta", seller="Testex Sp. z o.o.", status="oplacona")
    add_items(conn, a, ("Opłata abonamentowa", "60.00"), ("Energia czynna", "40.00"))
    b = inv(conn, B, "55.00", source="mpwik", issued="2026-08-01", due="2026-08-15")
    add_items(conn, b, ("Woda zimna", "55.00"))
    inv(conn, C, "66.00", source="inne", issued="2099-01-01", due="2099-01-15")


def _row(page: str, number: str) -> str:
    (row,) = [r for r in _results(page).split("<tr>") if number in r]
    return row


def _cell(row: str, name: str) -> str:
    return row.split(f"inv-{name}", 1)[1].split("</td>", 1)[0]


@pytest.mark.parametrize(
    ("q", "hit"),
    [
        ("testex", A),
        ("2002/26", B),
        ("energia", A),
        ("opłata", A),
        ("OPLATA", A),
        ("oplata", A),
        ("woda ZIMNA", B),
    ],
)
async def test_search_finds_seller_number_and_item(
    client: httpx.AsyncClient, service: Service, q: str, hit: str
) -> None:
    seed(service.conn)
    rows = _results((await client.get("/faktury", params={"q": q})).text)
    assert [n for n in (A, B, C) if n in rows] == [hit]


async def test_search_needs_all_words(client: httpx.AsyncClient, service: Service) -> None:
    seed(service.conn)
    page = (await client.get("/faktury", params={"q": "testex abonamentowa"})).text
    assert [n for n in (A, B, C) if n in _results(page)] == [A]
    rows = _results((await client.get("/faktury", params={"q": "mpwik energia"})).text)
    assert A not in rows and B not in rows


async def test_search_without_hits(client: httpx.AsyncClient, service: Service) -> None:
    seed(service.conn)
    page = (await client.get("/faktury", params={"q": "zzzz"})).text
    assert "Żadna faktura nie pasuje do filtrów." in _results(page)
    assert "Brak faktur." not in page


async def test_search_with_source_filter(client: httpx.AsyncClient, service: Service) -> None:
    seed(service.conn)
    none = _results((await client.get("/faktury?source=mpwik&q=testex")).text)
    assert "Żadna faktura nie pasuje do filtrów." in none
    only = _results((await client.get("/faktury?source=mpwik&q=2002")).text)
    assert B in only and A not in only


async def test_count_shows_shown_of_filtered(client: httpx.AsyncClient, service: Service) -> None:
    seed(service.conn)
    rows = _results((await client.get("/faktury?q=testex")).text)
    assert "1 z 3" in rows and f'href="{INGRESS}/faktury"' in rows
    rows = _results((await client.get("/faktury?q=testex&source=poczta")).text)
    assert "1 z 1" in rows


async def test_count_without_query_is_unchanged(
    client: httpx.AsyncClient, service: Service
) -> None:
    seed(service.conn)
    rows = _results((await client.get("/faktury")).text)
    assert "3 faktury" in rows and "wyczyść" not in rows


async def test_search_input_and_labels(client: httpx.AsyncClient, service: Service) -> None:
    seed(service.conn)
    page = (await client.get("/faktury")).text
    assert 'name="q"' in page and "sprzedawca, numer, pozycja" in page
    assert "<label>Źródło" in page and "wszyscy" not in page
    assert "<th>Pozycje</th>" in page
    assert page.index("<th>Pozycje</th>") < page.index("<th>Plik</th>")


async def test_positions_listed_with_amounts(client: httpx.AsyncClient, service: Service) -> None:
    seed(service.conn)
    row = _row((await client.get("/faktury")).text, A)
    assert '<details class="offer-more">' in row and '<details class="offer-more" open' not in row
    assert "2 pozycje" in row
    assert "Opłata abonamentowa — 60,00\xa0zł" in row
    assert "Energia czynna — 40,00\xa0zł" in row


@pytest.mark.parametrize(("count", "label"), [(1, "1 pozycja"), (2, "2 pozycje"), (5, "5 pozycji")])
async def test_positions_plural(
    client: httpx.AsyncClient, service: Service, count: int, label: str
) -> None:
    invoice = inv(service.conn, "FV/TEST/4004/26", "5.00")
    add_items(service.conn, invoice, *[(f"Pozycja {k}", "1.00") for k in range(count)])
    row = _row((await client.get("/faktury")).text, "FV/TEST/4004/26")
    assert f"<summary>{label}</summary>" in row


async def test_positions_open_only_on_item_hit(client: httpx.AsyncClient, service: Service) -> None:
    seed(service.conn)
    hit = _row((await client.get("/faktury?q=energia")).text, A)
    assert '<details class="offer-more" open>' in hit
    seller = _row((await client.get("/faktury?q=testex")).text, A)
    assert '<details class="offer-more">' in seller


async def test_empty_positions_cell_is_blank(client: httpx.AsyncClient, service: Service) -> None:
    seed(service.conn)
    assert '<td class="inv-items"></td>' in _row((await client.get("/faktury")).text, C)


async def test_position_name_is_escaped(client: httpx.AsyncClient, service: Service) -> None:
    invoice = inv(service.conn, "FV/TEST/6006/26", "1.00")
    add_items(service.conn, invoice, ("<script>x</script>", "1.00"))
    page = (await client.get("/faktury")).text
    assert "&lt;script&gt;x&lt;/script&gt;" in _row(page, "FV/TEST/6006/26")
    assert "<script>x</script>" not in page


async def test_unknown_currency_note(client: httpx.AsyncClient, service: Service) -> None:
    inv(service.conn, "FV/TEST/5005/26", "100.00")
    inv(service.conn, "FV/TEST/5006/26", "100.00", currency="PLN")
    service.conn.execute("UPDATE invoice SET currency = '' WHERE number = 'FV/TEST/5005/26'")
    page = (await client.get("/faktury")).text
    note = '<span class="muted small">waluta nieznana</span>'
    assert note in _cell(_row(page, "FV/TEST/5005/26"), "amount")
    assert "waluta nieznana" not in _row(page, "FV/TEST/5006/26")
