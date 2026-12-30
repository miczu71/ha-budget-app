"""Nieopłacone faktury w prognozie „Do wypłaty” (M37 E5)."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from decimal import Decimal

import pytest

from budget import forecast, ha_publisher, invoice_link, invoices, ledger
from budget.ask import sources
from budget.money import pl
from budget.recurring import schedule as sch
from budget.service import Service
from budget.snapshot import Snapshot
from budget.web.common import fmt_money

from .test_ask_sources import ctx
from .test_categorize_engine import add, conn
from .test_flex import serie
from .test_forecast import TODAY, at, build, due, piggy_of, seeded, snapshot
from .test_web import INGRESS, _client, service
from .test_web_home import _balances

__all__ = ["conn", "service"]


def inv(
    c: sqlite3.Connection,
    amount: str = "300.00",
    due_on: str | None = "2026-10-06",
    *,
    number: str = "FV/TEST/2001/26",
    source: str = "tauron",
    status: str = "nieoplacona",
    due_amount: str | None = None,
) -> int:
    invoice = invoices.Invoice(
        source=source,
        number=number,
        issued_on="2026-09-20",
        due_on=due_on,
        amount=Decimal(amount),
        due_amount=Decimal(due_amount if due_amount is not None else amount),
        gross=None,
        status=status,
        period_from=None,
        period_to=None,
        pdf=None,
    )
    with ledger.transaction(c):
        invoices.store(c, [invoice])
    row = c.execute(
        "SELECT id FROM invoice WHERE source = ? AND number = ?", (source, number)
    ).fetchone()
    return int(row[0])


def link(c: sqlite3.Connection, txn_id: int, invoice_id: int) -> None:
    c.execute(
        "INSERT INTO txn_invoice (txn_id, invoice_id, status) VALUES (?, ?, 'chosen')",
        (txn_id, invoice_id),
    )


def bill(
    invoice_id: int = 1,
    due_on: date | None = date(2026, 10, 6),
    amount: str = "300",
    source: str = "tauron",
) -> invoice_link.Bill:
    return invoice_link.Bill(invoice_id, source, due_on, Decimal(amount))


def bill_events(fc: forecast.Projection) -> list[forecast.Event]:
    return [e for e in fc.events if e.bill is not None]


def forecast_of(c: sqlite3.Connection, **kw: object) -> forecast.Forecast:
    fc = build(c, **kw)  # type: ignore[arg-type]
    assert fc is not None
    return fc


# --- które faktury (reguła 1) ---------------------------------------------------------------


def test_unpaid_takes_open_unlinked_invoices_with_due_amount(conn: sqlite3.Connection) -> None:
    a = inv(conn, "500.00", due_amount="120.00")
    b = inv(conn, number="FV/TEST/2002/26", status="czesciowo", due_on=None)
    c = inv(conn, number="X/TEST/2003/26", source="inne-zrodlo")
    inv(conn, number="FV/TEST/2004/26", status="w_toku")
    inv(conn, number="FV/TEST/2005/26", status="oplacona")
    inv(conn, number="FV/TEST/2006/26", due_amount="0.00")
    inv(conn, number="FV/TEST/2007/26", due_amount="-5.00")
    linked = inv(conn, number="FV/TEST/2008/26")
    link(conn, add(conn, "-300.00"), linked)
    found = {x.invoice_id: x for x in invoice_link.unpaid(conn)}
    assert set(found) == {a, b, c}
    assert found[a] == invoice_link.Bill(a, "tauron", date(2026, 10, 6), Decimal("120.00"))
    assert found[b].due_on is None
    assert (found[a].label, found[c].label) == ("Tauron", "INNE-ZRODLO")


# --- dzień i kwota (reguła 2) ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("due_on", "day"),
    [
        (date(2026, 10, 6), date(2026, 10, 6)),
        (date(2026, 9, 20), TODAY),
        (None, TODAY),
    ],
)
def test_project_places_bill_on_due_day_or_today(due_on: date | None, day: date) -> None:
    b = bill(due_on=due_on)
    p = forecast.project(
        free_now=Decimal(1000),
        today=TODAY,
        dues=[due(1, date(2026, 10, 10), "5000", "in")],
        bills=[b],
    )
    [e] = p.events
    assert (e.day, e.amount, e.label, e.href) == (day, Decimal(-300), "Faktura Tauron", "/faktury")
    assert p.bills == [b] and p.bills_total == Decimal(300)
    assert p.at_payday == Decimal("700.00") and p.outflows == []


def test_project_bill_past_horizon_stays_out() -> None:
    p = forecast.project(
        free_now=Decimal(1000),
        today=TODAY,
        dues=[due(1, date(2026, 10, 10), "5000", "in")],
        bills=[bill(due_on=date(2026, 10, 11))],
    )
    assert p.events == [] and p.bills == [] and p.bills_total == 0
    assert p.at_payday == Decimal("1000.00")


def test_project_covered_and_held_bills_cost_nothing() -> None:
    p = forecast.project(
        free_now=Decimal(1000),
        today=TODAY,
        dues=[],
        bills=[bill(1), bill(2)],
        covered_bills=frozenset({1}),
        held_bills=frozenset({2}),
    )
    assert [(e.covered, e.held, e.amount) for e in bill_events(p)] == [
        (True, False, 0),
        (False, True, 0),
    ]
    assert p.bills == [] and p.at_payday == Decimal(1000)


# --- zastępowanie szacunku serii (reguła 3) -------------------------------------------------


def test_replace_takes_nearest_open_term_of_vendor_series() -> None:
    dues = [
        due(1, date(2026, 10, 7), "200", "out"),
        due(1, date(2026, 11, 7), "200", "out"),
        due(2, date(2026, 10, 6), "50", "out"),  # inny dostawca
        due(3, date(2026, 10, 6), "50", "out"),  # bez dostawcy
        due(4, date(2026, 10, 6), "50", "out", sch.PAID),
        due(5, date(2026, 10, 6), "50", "in"),
    ]
    vendors = {1: "tauron", 2: "mpwik", 4: "tauron", 5: "tauron"}
    left, replaced = forecast.replace_estimates(dues, [bill(9)], vendors)
    assert left == dues[1:] and replaced == {9: dues[0]}


def test_replace_late_term() -> None:
    dues = [due(1, date(2026, 9, 25), "200", "out", sch.LATE)]
    left, replaced = forecast.replace_estimates(dues, [bill()], {1: "tauron"})
    assert left == [] and replaced == {1: dues[0]}


@pytest.mark.parametrize(
    ("days", "replaces"), [(sch.MATCH_DAYS, True), (sch.MATCH_DAYS + 1, False)]
)
def test_replace_only_within_match_days(days: int, replaces: bool) -> None:
    dues = [due(1, date(2026, 10, 6) + timedelta(days=days), "200", "out")]
    left, replaced = forecast.replace_estimates(dues, [bill()], {1: "tauron"})
    assert (left == [], replaced == {1: dues[0]}) == (replaces, replaces)


def test_replace_two_bills_share_one_term_and_undated_replaces_nothing() -> None:
    dues = [due(1, date(2026, 10, 7), "200", "out"), due(1, date(2026, 11, 7), "200", "out")]
    bills = [bill(1), bill(2, date(2026, 10, 9)), bill(3, None)]
    left, replaced = forecast.replace_estimates(dues, bills, {1: "tauron"})
    assert left == dues[1:] and replaced == {1: dues[0], 2: dues[0]}


def test_replace_second_bill_prefers_series_not_yet_replaced() -> None:
    dues = [due(1, date(2026, 10, 7), "200", "out"), due(2, date(2026, 10, 14), "90", "out")]
    bills = [bill(1), bill(2, date(2026, 10, 8))]  # obie bliżej serii 1
    left, replaced = forecast.replace_estimates(dues, bills, {1: "tauron", 2: "tauron"})
    assert left == [] and replaced == {1: dues[0], 2: dues[1]}


# --- seria dostawcy (reguła 4) --------------------------------------------------------------


def test_vendor_series_by_name_and_by_linked_transaction(conn: sqlite3.Connection) -> None:
    by_name = serie(conn, "Tauron dom", "200.00")
    folded = serie(conn, "wodociągi", "80.00")
    by_link = serie(conn, "prad", "200.00")
    serie(conn, "czynsz", "900.00")
    serie(conn, "tauron zwrot", "10.00", direction="in")
    serie(conn, "tauron stary", "10.00", status="ended")
    paid = inv(conn, status="oplacona", due_amount="0.00")
    link(conn, add(conn, "-200.00", "transfer_out", "x", "ODBIORCA prad"), paid)
    assert invoice_link.vendor_series(Snapshot(conn)) == {
        by_name: "tauron",
        folded: "mpwik",
        by_link: "tauron",
    }


def test_vendor_series_ignores_unknown_source(conn: sqlite3.Connection) -> None:
    serie(conn, "prad", "200.00")
    paid = inv(conn, source="inne-zrodlo", status="oplacona", due_amount="0.00")
    link(conn, add(conn, "-200.00", "transfer_out", "x", "ODBIORCA prad"), paid)
    assert invoice_link.vendor_series(Snapshot(conn)) == {}


# --- held (reguła 6) ------------------------------------------------------------------------


def test_held_bills_take_what_series_leave_in_pending() -> None:
    dues = [due(1, TODAY, "5000", "out")]
    bills = [
        bill(1, date(2026, 10, 1), "300"),
        bill(2, TODAY, "900"),  # nie mieści się w reszcie
        bill(3, TODAY, "100"),
        bill(4, date(2026, 10, 4), "10"),  # termin po dniu migawki
        bill(5, None, "10"),
    ]
    assert forecast.held_bills(bills, dues, Decimal(5410), TODAY) == frozenset({1, 3})
    assert forecast.held_bills(bills, dues, Decimal(5200), TODAY) == frozenset({3})
    assert forecast.held_bills(bills, dues, Decimal(0), TODAY) == frozenset()


@pytest.mark.parametrize(("days", "taken"), [(sch.MATCH_DAYS, True), (sch.MATCH_DAYS + 1, False)])
def test_held_bills_skip_long_overdue(days: int, taken: bool) -> None:
    bills = [bill(1, TODAY - timedelta(days=days))]
    assert forecast.held_bills(bills, [], Decimal(300), TODAY) == frozenset({1} if taken else ())


def test_held_bills_use_replaced_estimate_when_earlier() -> None:
    bills = [bill(1, date(2026, 10, 9))]  # termin po dniu migawki
    assert forecast.held_bills(bills, [], Decimal(300), TODAY, {1: TODAY}) == frozenset({1})
    later = {1: date(2026, 10, 4)}
    assert forecast.held_bills(bills, [], Decimal(300), TODAY, later) == frozenset()
    past = [bill(1, date(2026, 10, 1))]  # termin faktury wcześniejszy niż szacunek
    assert forecast.held_bills(past, [], Decimal(300), TODAY, later) == frozenset({1})


# --- całość z bazy --------------------------------------------------------------------------


def test_build_counts_bill_on_due_day(conn: sqlite3.Connection) -> None:
    seeded(conn)
    serie(conn, "pensja", "9000.00", direction="in")  # 7.10
    inv(conn, "500.00", due_amount="120.00")
    fc = forecast_of(conn)
    assert fc.bills_total == Decimal("120.00")
    assert [(e.day, e.amount) for e in bill_events(fc)] == [(date(2026, 10, 6), Decimal("-120.00"))]
    assert fc.at_payday == fc.free_now - 120


@pytest.mark.parametrize("due_on", ["2026-09-20", None])
def test_build_overdue_and_undated_bill_land_today(
    conn: sqlite3.Connection, due_on: str | None
) -> None:
    seeded(conn)
    inv(conn, due_on=due_on)
    fc = forecast_of(conn)
    assert [e.day for e in bill_events(fc)] == [TODAY]
    assert fc.days[0][1] == fc.free_now - 300


@pytest.mark.parametrize(
    "kw", [{"status": "w_toku"}, {"status": "oplacona"}, {"due_amount": "0.00"}, {"linked": True}]
)
def test_build_skips_closed_bills(conn: sqlite3.Connection, kw: dict[str, str]) -> None:
    seeded(conn)
    serie(conn, "tauron", "200.00")
    linked = kw.pop("linked", None)
    invoice = inv(conn, **kw)  # type: ignore[arg-type]
    if linked:
        link(conn, add(conn, "-1.00", day="2026-08-01"), invoice)
    fc = forecast_of(conn)
    assert bill_events(fc) == [] and fc.series_out == Decimal("200.00")


def test_build_bill_replaces_series_estimate_by_name(conn: sqlite3.Connection) -> None:
    seeded(conn)
    serie(conn, "pensja", "9000.00", direction="in")
    serie(conn, "tauron", "200.00")
    serie(conn, "mpwik", "80.00")  # inny dostawca nietknięty
    serie(conn, "czynsz", "900.00")
    inv(conn)
    fc = forecast_of(conn)
    assert sorted(d.series.name for d in fc.outflows) == ["Seria czynsz", "Seria mpwik"]
    assert fc.series_out == Decimal("980.00") and fc.bills_total == Decimal("300.00")
    assert fc.at_payday == fc.free_now - 1280


def test_build_bill_replaces_series_estimate_by_linked_transaction(
    conn: sqlite3.Connection,
) -> None:
    seeded(conn)
    serie(conn, "prad", "200.00")
    old = inv(conn, number="FV/TEST/1999/26", status="oplacona", due_amount="0.00")
    link(conn, add(conn, "-200.00", "transfer_out", "x", "ODBIORCA prad", day="2026-09-07"), old)
    inv(conn)
    fc = forecast_of(conn)
    assert fc.outflows == [] and fc.bills_total == Decimal("300.00")


@pytest.mark.parametrize("due_on", [None, "2026-10-23"])  # bez terminu / dalej niż MATCH_DAYS
def test_build_bill_that_replaces_nothing(conn: sqlite3.Connection, due_on: str | None) -> None:
    seeded(conn)
    serie(conn, "tauron", "200.00")  # 7.10
    inv(conn, due_on=due_on)
    fc = forecast_of(conn)
    assert fc.series_out == Decimal("200.00")
    assert len(bill_events(fc)) == 1


def test_build_bill_after_payday_removes_estimate_but_is_not_counted(
    conn: sqlite3.Connection,
) -> None:
    seeded(conn)
    serie(conn, "pensja", "9000.00", direction="in")
    serie(conn, "tauron", "200.00")
    inv(conn, due_on="2026-10-15")
    fc = forecast_of(conn)
    assert fc.payday == date(2026, 10, 7)
    assert fc.outflows == [] and fc.bills == [] and bill_events(fc) == []
    assert fc.at_payday == fc.free_now


def test_build_two_bills_for_one_term(conn: sqlite3.Connection) -> None:
    seeded(conn)
    serie(conn, "tauron", "200.00")
    inv(conn)
    inv(conn, "40.00", "2026-10-09", number="FV/TEST/2002/26")
    fc = forecast_of(conn)
    assert fc.outflows == [] and fc.bills_total == Decimal("340.00")


def test_build_bill_of_piggy_covered_series_costs_nothing(conn: sqlite3.Connection) -> None:
    seeded(conn)
    yearly = serie(conn, "tauron", "480.00", cadence="Y")
    add(conn, "-480.00", "card", "F1", "ODBIORCA tauron", day="2025-10-05")
    piggy_of(conn, target="", due_date="", series_id=yearly, opening_balance="500")
    inv(conn, "500.00")
    fc = forecast_of(conn)
    [e] = bill_events(fc)
    assert e.covered and e.amount == 0
    assert fc.bills == [] and fc.series_out == 0


def test_build_piggy_covers_bills_only_up_to_its_balance(conn: sqlite3.Connection) -> None:
    seeded(conn)
    yearly = serie(conn, "tauron", "480.00", cadence="Y")
    add(conn, "-480.00", "card", "F1", "ODBIORCA tauron", day="2025-10-05")
    piggy_of(conn, target="", due_date="", series_id=yearly, opening_balance="500")
    later = inv(conn, "250.00", "2026-10-09", number="FV/TEST/2002/26")
    first = inv(conn, "300.00")  # termin 6.10 — bierze z salda pierwsza
    last = inv(conn, "40.00", "2026-10-10", number="FV/TEST/2003/26")
    fc = forecast_of(conn)
    assert [(e.bill.invoice_id, e.covered, e.amount) for e in bill_events(fc) if e.bill] == [
        (first, True, 0),
        (later, False, Decimal(-50)),
        (last, False, Decimal(-40)),
    ]
    assert fc.bills_total == Decimal(90) and fc.at_payday == fc.free_now - 90


def test_build_bill_already_held_by_bank(conn: sqlite3.Connection) -> None:
    serie(conn, "czynsz", "5000.00")  # termin 7.
    snapshot(conn, 1, "ITBD", "7300.00", "2026-10-07T04:30:00+00:00")
    snapshot(conn, 1, "ITAV", "2000.00", "2026-10-07T04:30:00+00:00")
    inv(conn)  # termin 6.10, 300 zł = reszta blokad po serii
    fc = forecast_of(conn, today=date(2026, 10, 7))
    [e] = bill_events(fc)
    assert e.held and e.amount == 0
    assert fc.bills == [] and fc.series_out == 0 and fc.days[0][1] == Decimal("2000.00")


def test_build_long_overdue_bill_is_not_held(conn: sqlite3.Connection) -> None:
    snapshot(conn, 1, "ITBD", "2300.00", "2026-10-03T10:00:00+02:00")
    snapshot(conn, 1, "ITAV", "2000.00", "2026-10-03T10:00:00+02:00")
    inv(conn, due_on="2026-09-10")
    fc = forecast_of(conn)
    [e] = bill_events(fc)
    assert not e.held and e.amount == Decimal(-300)


def test_build_bill_paid_early_is_held_by_estimate_date(conn: sqlite3.Connection) -> None:
    serie(conn, "tauron", "300.00")  # termin 7.
    snapshot(conn, 1, "ITBD", "2300.00", "2026-10-07T04:30:00+00:00")
    snapshot(conn, 1, "ITAV", "2000.00", "2026-10-07T04:30:00+00:00")
    inv(conn, due_on="2026-10-15")
    fc = forecast_of(conn, today=date(2026, 10, 7))
    [e] = bill_events(fc)
    assert e.held and e.amount == 0
    assert fc.bills == [] and fc.series_out == 0 and fc.at_payday == Decimal("2000.00")


def test_build_replaced_term_does_not_use_up_pending(conn: sqlite3.Connection) -> None:
    serie(conn, "tauron", "5000.00")
    snapshot(conn, 1, "ITBD", "7000.00", "2026-10-07T04:30:00+00:00")
    snapshot(conn, 1, "ITAV", "2000.00", "2026-10-07T04:30:00+00:00")
    inv(conn)
    fc = forecast_of(conn, today=date(2026, 10, 7))
    assert [e.held for e in fc.events] == [True] and fc.events[0].bill is not None


# --- powierzchnie ----------------------------------------------------------------------------


def test_entity_and_ask_fact_show_bills(conn: sqlite3.Connection) -> None:
    seeded(conn)
    before = sources.run("payday", ctx(conn, at(3)))
    assert not [f for f in before.facts if f.label.startswith("Faktury")]
    inv(conn)
    ents = {e.key: e for e in ha_publisher.forecast_entities(forecast_of(conn))}
    assert ents["forecast_at_payday"].attributes["invoices_before"] == "300.00"
    res = sources.run("payday", ctx(conn, at(3)))
    facts = {f.label: f.value for f in res.facts}
    assert facts["Faktury do zapłaty przed wypłatą"] == pl(Decimal(300), "PLN")
    assert "FV/TEST" not in str(res.for_llm())


async def test_home_tile_shows_overdue_bill(service: Service) -> None:
    _balances(service.conn)
    today = service.now().date()
    inv(service.conn, "123.45", (today - timedelta(days=2)).isoformat())
    async with _client(service) as client:
        page = (await client.get("/")).text
    tile = page.split('id="fc-body"', 1)[1]
    assert "Faktury (1)" in tile and "− " + fmt_money("123.45", "PLN") in tile
    assert "Faktura Tauron" in tile and "po terminie" in tile
    assert f'href="{INGRESS}/faktury"' in tile.split('class="rows fc-list"', 1)[1]


async def test_home_tile_shows_held_bill_amount(service: Service) -> None:
    _balances(service.conn)
    [fetched] = service.conn.execute("SELECT max(fetched_at) FROM balance_snapshot").fetchone()
    snapshot(service.conn, 1, "ITBD", "9300.00", fetched)  # to samo pobranie co ITAV
    inv(service.conn, "123.45", service.now().date().isoformat())
    async with _client(service) as client:
        page = (await client.get("/")).text
    # tylko kafel prognozy: niżej dzwonek bywa „po terminie” za kartę, zależnie od dnia
    tile = page.split('id="fc-body"', 1)[1].split("</section>", 1)[0]
    assert fmt_money("123.45", "PLN") + " — bank już odjął od salda" in tile
    assert "Faktury (" not in tile and "po terminie" not in tile


async def test_home_tile_without_bills_has_no_bill_cell(service: Service) -> None:
    _balances(service.conn)
    async with _client(service) as client:
        page = (await client.get("/")).text
    assert "Faktury (" not in page


def test_build_piggy_spent_on_a_bill_does_not_pay_the_next_due(conn: sqlite3.Connection) -> None:
    sid = serie(conn, "tauron", "300.00")
    conn.execute("UPDATE series SET anchor_day = 28 WHERE id = ?", (sid,))
    for day in ("2026-10-28", "2026-11-28"):
        add(conn, "-300.00", "transfer_out", f"tauron {day}", "ODBIORCA tauron", day=day)
    snapshot(conn, 1, "ITAV", "5000.00", "2027-01-02T08:00:00+01:00")
    piggy_of(conn, target="", due_date="", series_id=sid, opening_balance="300")
    inv(conn, "300.00", "2026-12-28")  # zaległy termin z grudnia
    fc = forecast_of(conn, today=date(2027, 1, 2))
    assert [e.covered for e in bill_events(fc)] == [True]
    assert [(d.due, d.series.id) for d in fc.outflows] == [(date(2027, 1, 28), sid)]
