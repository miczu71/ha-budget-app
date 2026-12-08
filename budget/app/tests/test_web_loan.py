"""Panel M9 E1: ekran „Kredyt”."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from datetime import date, datetime

import httpx
import pytest

from budget import loan, money, wibor
from budget.service import Service
from budget.storage import db

from .test_loan import _series, make
from .test_loan_compare import daily, history, move_payment_day_after_reprice, old_loan
from .test_web import INGRESS, _client

__all__ = ["service"]
from .test_web import service

NEW = {
    "name": "Dom",
    "principal": "100000",
    "principal_date": "2099-01-21",
    "reference_rate": "4",
    "margin": "2",
    "installment_kind": "equal",
    "last_payment_date": "2100-01-20",
    "payment_day": "20",
}


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zapis kredytu z porównaniem czyta notowania w tle — testy nie wychodzą do sieci."""

    async def refresh(*args: object) -> None:
        return None

    monkeypatch.setattr(wibor, "refresh", refresh)


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(service) as c:
        yield c


async def test_create_shows_summary_and_schedule(client: httpx.AsyncClient) -> None:
    page = (await client.get("/loan")).text
    assert "Nowy kredyt" in page and f'href="{INGRESS}/loan"' in page
    assert (await client.post("/loan", data=NEW)).status_code == 303
    page = (await client.get("/loan")).text
    assert "Dom" in page and "Harmonogram" in page and "6.00%" in page
    assert "12 rat do spłaty" in page
    assert "20.02.99" in page and "&lt;li" not in page  # wiersze z makra jako HTML


async def test_bad_input_is_an_error_and_edit_updates(client: httpx.AsyncClient) -> None:
    await client.post("/loan", data={**NEW, "principal": "0"})
    assert "kapitał" in (await client.get("/loan")).text
    await client.post("/loan", data=NEW)
    await client.post("/loan/1", data={**NEW, "margin": "1,5"})
    assert "5.50%" in (await client.get("/loan")).text
    assert (await client.post("/loan/1/archive")).status_code == 303
    assert "Nowy kredyt" in (await client.get("/loan")).text


async def test_calc_verdict_flips_with_savings_rate(client: httpx.AsyncClient) -> None:
    await client.post("/loan", data=NEW)
    page = (await client.get("/loan")).text
    assert 'hx-get="' in page and "/loan/1/calc" in page and "Nadpłata dziś" in page
    base = "/loan/1/calc?lump=20000&table=1&months="
    low = (await client.get(f"{base}&savings_rate=1")).text
    assert "Nadpłata wychodzi lepiej" in low and low.count("p.p.</th>") == 5
    high = (await client.get(f"{base}&savings_rate=30")).text
    assert "Oszczędności wychodzą lepiej" in high
    idle = (await client.get("/loan/1/calc?table=1")).text
    assert "Bez nadpłaty:" in idle and "Krótszy okres" in idle


async def test_calc_wibor_table_only_when_open(client: httpx.AsyncClient) -> None:
    await client.post("/loan", data=NEW)
    closed = (await client.get("/loan/1/calc?lump=20000&table=0")).text
    assert "Porównaj warianty" in closed and "loan-table" not in closed
    opened = (await client.get("/loan/1/calc?lump=20000&table=1&wibor_step=0.5")).text
    assert "loan-table" in opened and "-0,5 p.p." in opened and "-2 p.p." not in opened
    assert (
        "+1 p.p." in opened and "+0,5 p.p." in opened and '<option value="0.5" selected>' in opened
    )
    bad = (await client.get("/loan/1/calc?lump=20000&table=1&wibor_step=7")).text
    assert "+2 p.p." in bad  # nieznany krok → 1 p.p.


async def test_calc_reports_bad_input_and_unknown_loan(client: httpx.AsyncClient) -> None:
    await client.post("/loan", data=NEW)
    assert "skrócenie" in (await client.get("/loan/1/calc?variant=zzz")).text
    assert "niepoprawna kwota" in (await client.get("/loan/1/calc?lump=abc")).text
    assert "Nie ma takiego kredytu" in (await client.get("/loan/9/calc")).text


async def test_forecast_shows_after_reset_date_and_quote(
    client: httpx.AsyncClient, service: Service
) -> None:
    await client.post("/loan", data={**NEW, "rate_reset_date": "2098-12-09"})
    assert "rata ≈" not in (await client.get("/loan")).text  # jeszcze bez notowań WIBOR
    db.kv_set(service.conn, "wibor", {"quotes": {"2026-01-02": "5.50"}})
    page = (await client.get("/loan")).text
    assert "rata ≈" in page and "WIBOR 3M 5.50% z 02.01" in page and "wyższa o" in page
    assert 'name="rate_reset_date"' in page


async def test_series_is_set_in_the_form_not_on_the_card(
    client: httpx.AsyncClient, service: Service
) -> None:
    from decimal import Decimal

    from budget.categorize.rules import Conditions
    from budget.recurring import series as S

    sid = S.insert(
        service.conn, name="Rata hipoteki", direction="out", cadence="M", conditions=Conditions(),
        expected=Decimal("100"), tolerance=Decimal("10"), anchor_day=20, status="active",
        origin="manual", key=None,
    )  # fmt: skip
    await client.post("/loan", data=NEW)
    page = (await client.get("/loan")).text
    assert "Powiąż serię rat" in page and "Seria rat w księdze" not in page.split("Nowy kredyt")[0]
    await client.post("/loan/1", data={**NEW, "series_id": str(sid)})
    page = (await client.get("/loan")).text
    assert "Powiąż serię rat" not in page
    assert 'action="' + INGRESS + '/loan/1/series"' not in page
    assert (await client.get("/loan?edit=1")).text.count(f'value="{sid}" selected') == 1
    await client.post("/loan/1", data=NEW)  # puste pole = odpięcie
    assert "Powiąż serię rat" in (await client.get("/loan")).text


async def test_form_takes_convention_from_index_and_shows_it_on_edit(
    client: httpx.AsyncClient, service: Service
) -> None:
    page = (await client.get("/loan")).text
    assert "WIBOR 3M" in page and "POLSTR 1M" in page and "wg wskaźnika" in page
    assert "WIBOR/WIRON" not in page
    blank = {"reset_months": "", "day_count": "", "round_installment": ""}
    data = {**NEW, **blank, "reference_index": "POLSTR1M", "reference_rate": "3,12345"}
    assert (await client.post("/loan", data=data)).status_code == 303
    lo = loan.get(service.conn, 1)
    assert (lo.reset_months, lo.day_count, lo.round_installment) == (1, "ACT365", "1")
    page = (await client.get("/loan?edit=1")).text
    assert 'value="3.12345"' in page and "5.12345%" in page
    for value in ("POLSTR1M", "1", "ACT365"):
        assert f'<option value="{value}" selected>' in page
    await client.post("/loan/1", data={**data, "day_count": "30E360"})
    assert loan.get(service.conn, 1).day_count == "30E360"


async def test_form_keeps_late_first_installment(
    client: httpx.AsyncClient, service: Service
) -> None:
    assert "Pierwsza rata (tylko gdy" in (await client.get("/loan")).text
    await client.post("/loan", data={**NEW, "first_payment_date": "2099-03-20"})
    assert str(loan.get(service.conn, 1).first_payment_date) == "2099-03-20"
    page = (await client.get("/loan?edit=1")).text
    assert 'name="first_payment_date" value="2099-03-20"' in page
    assert "11 rat do spłaty" in page


async def test_polstr_loan_is_labelled_and_lowers_the_installment_by_default(
    client: httpx.AsyncClient, service: Service
) -> None:
    await client.post("/loan", data={**NEW, "rate_reset_date": "2099-02-20"})
    page = (await client.get("/loan")).text
    assert "Zmiana WIBOR 3M" in page and '<option value="lower">' in page
    assert "Ostatnia albo pierwsza przyszła zmiana" in page
    await client.post(
        "/loan/1",
        data={**NEW, "reference_index": "POLSTR1M", "rate_reset_date": "2099-02-20"},
    )
    db.kv_set(service.conn, "polstr1m", {"quotes": {"2026-01-02": "5.12345"}})
    page = (await client.get("/loan")).text
    assert "POLSTR 1M 5.12345% z 02.01" in page and "oprocentowanie 7.12345%" in page
    assert "Zmiana POLSTR 1M" in page and '<option value="lower" selected>' in page
    calc = (await client.get("/loan/1/calc?table=1&margin=1,23456")).text
    assert "5.23456%" in calc  # marża do 5 miejsc
    assert "innym POLSTR 1M" in calc and "<th>POLSTR 1M</th>" in calc
    assert "marżę" in (await client.get("/loan/1/calc?margin=abc")).text


async def test_watch_reads_only_indexes_of_active_loans(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, list[date]]] = []

    async def refresh(conn: object, now: object, index: str, wanted: list[date]) -> None:
        asked.append((index, wanted))

    monkeypatch.setattr(wibor, "refresh", refresh)
    await service.watch_wibor()
    assert asked == []
    # pierwsza zmiana w przyszłości: nie ma wcześniejszej, której notowanie trzeba dociągnąć
    data = {**NEW, "reference_index": "POLSTR1M", "rate_reset_date": "2099-02-20"}
    await client.post("/loan", data=data)
    await service.watch_wibor()
    assert asked == [("POLSTR1M", [date(2099, 2, 20)])]


async def test_loan_card_shows_last_reprice_and_watch_does_it_without_notify(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refresh(conn: object, now: object, index: str, wanted: list[date]) -> None:
        asked.append(wanted)

    asked: list[list[date]] = []
    monkeypatch.setattr(wibor, "refresh", refresh)
    monkeypatch.setattr(service, "now", lambda: datetime(2026, 4, 21, 7))
    refreshed: list[bool] = []
    monkeypatch.setattr(service, "refresh_soon", lambda: refreshed.append(True))
    data = {
        **NEW,
        "reference_index": "POLSTR1M",
        "principal_date": "2026-01-20",
        "last_payment_date": "2027-01-20",
        "rate_reset_date": "2026-02-20",
        "installment": "8600",
    }
    await client.post("/loan", data=data)
    assert "Przeliczono automatycznie" not in (await client.get("/loan")).text
    quoted = {"2026-02-20": "5.00000", "2026-03-20": "5.00000", "2026-04-20": "5.00000"}
    db.kv_set(service.conn, "polstr1m", {"quotes": quoted})
    assert not service.settings.summary_notify_service
    refreshed.clear()  # zapis formularza też odświeża encje
    await service.watch_wibor()
    # wszystkie zaległe dni zmiany, nie tylko ostatni
    assert {date(2026, 2, 20), date(2026, 3, 20), date(2026, 4, 20)} <= set(asked[0])
    assert loan.get(service.conn, 1).principal_date == date(2026, 2, 20)
    assert refreshed == [True]  # encje HA po przeliczeniu
    await service.watch_wibor()
    assert refreshed == [True]  # bez zmian nie ma czego odświeżać
    page = (await client.get("/loan")).text
    assert "Przeliczono automatycznie 20.02.2026" in page and "4.00% → 5.00%" in page
    assert "rata z banku sprzed" in page


async def test_polstr_loan_explains_the_rules_and_wibor_does_not(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 4, 19, 7)
    monkeypatch.setattr(service, "now", lambda: now)
    data = {
        **NEW,
        "principal_date": "2026-01-20",
        "last_payment_date": "2027-01-20",
        "rate_reset_date": "2026-02-20",
    }
    await client.post("/loan", data=data)
    page = (await client.get("/loan")).text
    assert "Jak liczona jest rata" not in page and "Następne przeliczenie" not in page
    await client.post("/loan/1", data={**data, "reference_index": "POLSTR1M"})
    page = (await client.get("/loan")).text
    assert "Następne przeliczenie: 20.04.2026" in page
    assert "<summary>Jak liczona jest rata</summary>" in page
    for text in (
        "POLSTR 1M + marża",
        "co miesiąc w dniu raty",
        "jeszcze po starej stopie",
        "z poprzedniego dnia roboczego",
        "dzwonkiem i powiadomieniem",
        "nie banku",
        "nie jest nadpisywana",
    ):
        assert text in page
    now = datetime(2026, 4, 20, 7)  # dzień zmiany, jeszcze bez przeliczenia
    assert "Następne przeliczenie: 20.04.2026" in (await client.get("/loan")).text
    now = datetime(2027, 1, 5, 7)  # została tylko ostatnia rata
    page = (await client.get("/loan")).text
    assert "Następne przeliczenie" not in page and "Jak liczona jest rata" in page


async def test_series_of_another_loan_rejects_the_whole_form(
    client: httpx.AsyncClient, service: Service
) -> None:
    sid = str(_series(service.conn))
    await client.post("/loan", data={**NEW, "series_id": sid})
    second = {**NEW, "name": "Drugi", "series_id": sid}
    await client.post("/loan", data=second)
    assert "już powiązana" in (await client.get("/loan")).text
    assert [lo.name for lo in loan.all_loans(service.conn)] == ["Dom"]
    await client.post("/loan", data={**second, "series_id": ""})
    await client.post("/loan/2", data={**second, "margin": "1"})
    assert str(loan.get(service.conn, 2).margin) == "2.00"


async def test_calc_schedule_lists_all_rates_after_changes(client: httpx.AsyncClient) -> None:
    await client.post("/loan", data=NEW)
    closed = (await client.get("/loan/1/calc?monthly=1000&schedule=0")).text
    assert "Harmonogram rat po zmianach" in closed and "row-date" not in closed
    assert 'class="piggy-new" ontoggle' in closed and 'piggy-new" open' not in closed
    opened = (await client.get("/loan/1/calc?monthly=1000&schedule=1")).text
    head = re.search(
        r"Harmonogram rat po zmianach \((\d+) rat[ay]?, ostatnia (\d\d\.\d{4})\)", opened
    )
    assert head is not None and head.group(2) != "01.2100"  # nadpłata skraca kredyt
    assert opened.count('class="row-date"') == int(head.group(1)) < 12
    assert "nadpłata" in opened and "saldo" in opened
    no_change = (await client.get("/loan/1/calc?schedule=1")).text
    assert no_change.count('class="row-date"') == 12 and "nadpłata" not in no_change
    assert "ostatnia 01.2100" in no_change
    assert "−" not in no_change  # bez nadpłaty rata taka sama jak w banku


async def test_calc_schedule_marks_rate_difference_without_breaking_pairs(
    client: httpx.AsyncClient,
) -> None:
    await client.post("/loan", data=NEW)
    up = (await client.get("/loan/1/calc?schedule=1&wibor_delta=1")).text
    assert '<span class="nowrap">rata +' in up and "rata −" not in up
    low = (await client.get("/loan/1/calc?schedule=1&monthly=1000&variant=lower")).text
    assert '<span class="nowrap">rata −' in low
    assert '<span class="nowrap">nadpłata ' in low and '<span class="nowrap">saldo ' in low


@pytest.mark.parametrize(("count", "word"), [(1, "rata"), (3, "raty"), (12, "rat")])
async def test_calc_schedule_heading_declines_the_count(
    client: httpx.AsyncClient, count: int, word: str
) -> None:
    last = {1: "2099-02-20", 3: "2099-04-20", 12: "2100-01-20"}[count]
    await client.post("/loan", data={**NEW, "last_payment_date": last})
    page = (await client.get("/loan/1/calc")).text
    assert f"({count} {word}, ostatnia" in page


async def test_form_saves_compare_loan_and_keeps_it_on_edit(
    client: httpx.AsyncClient, service: Service
) -> None:
    await client.post("/loan", data={**NEW, "name": "Stary"})
    assert 'name="compare_loan_id"' not in (await client.get("/loan")).text
    await client.post("/loan/1/archive")
    page = (await client.get("/loan")).text
    assert "Porównaj odsetki z" in page and '<option value="1">Stary</option>' in page
    await client.post("/loan", data={**NEW, "compare_loan_id": "1"})
    assert loan.get(service.conn, 2).compare_loan_id == 1
    page = (await client.get("/loan?edit=2")).text
    assert '<option value="1" selected>Stary</option>' in page
    await client.post("/loan/2", data=NEW)  # formularz bez pola nie czyści wyboru
    assert loan.get(service.conn, 2).compare_loan_id == 1
    await client.post("/loan/2", data={**NEW, "compare_loan_id": "2"})
    assert "samym sobą" in (await client.get("/loan")).text
    await client.post("/loan/2", data={**NEW, "compare_loan_id": ""})
    assert loan.get(service.conn, 2).compare_loan_id is None


def _compare_setup(service: Service, now: datetime, **old: object) -> None:
    """Stary kredyt (zarchiwizowany) i nowy z marżą 1 zamiast 2; WIBOR 3M od 1 stycznia."""
    old_id = old_loan(service.conn, **old)
    make(service.conn, name="Nowy", margin="1", compare_loan_id=str(old_id))
    history(service.conn, daily(date(2026, 1, 1), now.date()))


async def test_compare_card_shows_difference_and_chart(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 6, 15, 7)
    monkeypatch.setattr(service, "now", lambda: now)
    _compare_setup(service, now)
    page = (await client.get("/loan")).text
    assert "Odsetki: porównanie z „Stary”" in page
    assert "Do dziś" in page and "mniej o" in page and "Do końca" in page
    assert 'class="bars cmp-svg"' in page and "cmp-forecast" in page  # wykres z prognozą
    assert "Raty: odsetki teraz" in page and "prognoza" in page


async def test_compare_card_is_missing_without_compare_loan(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "now", lambda: datetime(2026, 6, 15, 7))
    make(service.conn, name="Sam")
    assert "Odsetki: porównanie" not in (await client.get("/loan")).text


async def test_compare_problem_replaces_the_card(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 6, 15, 7)
    monkeypatch.setattr(service, "now", lambda: now)
    _compare_setup(service, now, rate_reset_date=None)
    page = (await client.get("/loan")).text
    assert "nie ma daty zmiany oprocentowania" in page
    assert "Odsetki: porównanie z" in page and "Do dziś" not in page and "cmp-svg" not in page


async def test_compare_before_first_installment_says_when_it_comes(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 1, 10, 7)
    monkeypatch.setattr(service, "now", lambda: now)
    _compare_setup(service, now)
    page = (await client.get("/loan")).text
    tiles = _tiles(page)
    assert "0,00\xa0zł" in tiles and "pierwsza rata 20.02.2026" in tiles
    assert "Do dziś" in page and "cmp-forecast" in page


def _tiles(page: str) -> str:
    """Blok `stats` karty porównania."""
    card = page.split('id="loan-compare-', 1)[1]
    return card.split('<div class="stats cmp-stats">', 1)[1].split("<p", 1)[0]


@pytest.mark.parametrize(("margin", "word"), [("3", "więcej o"), ("2", "tyle samo")])
async def test_compare_tiles_say_more_or_the_same_with_exact_amounts(
    client: httpx.AsyncClient,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    margin: str,
    word: str,
) -> None:
    now = datetime(2026, 6, 15, 7)
    monkeypatch.setattr(service, "now", lambda: now)
    old = old_loan(service.conn)
    new = make(service.conn, name="Nowy", margin=margin, compare_loan_id=str(old))
    history(service.conn, daily(date(2026, 1, 1), now.date()))
    mine = loan.schedule(loan.get(service.conn, new))
    base = loan.schedule(loan.get(service.conn, make(service.conn, name="Wzór")))
    tiles = _tiles((await client.get("/loan")).text)
    assert "Do dziś" in tiles and "Do końca" in tiles
    assert "szacunek przy dzisiejszych stopach" in tiles
    if margin == "2":
        assert tiles.count(word) == 2
        return
    for count in (4, len(mine)):  # raty do dziś i wszystkie
        diff = sum(i.interest for i in mine[:count]) - sum(i.interest for i in base[:count])
        assert f"{word} {money.pl(diff, 'PLN')}" in tiles


async def test_compare_card_states_start_quote_and_warnings(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 6, 15, 7)
    monkeypatch.setattr(service, "now", lambda: now)
    _compare_setup(service, now)
    page = (await client.get("/loan")).text
    assert f"Od kapitału {money.pl(100000, 'PLN')} na dzień 21.01.2026" in page
    assert "WIBOR 3M z 15.06.2026" in page
    assert "Brakuje" not in page and "wstępna" not in page and "stawkę wpisaną" not in page
    history(service.conn, daily(date(2026, 4, 1), now.date()))
    assert "stawkę wpisaną w starym kredycie" in (await client.get("/loan")).text


@pytest.mark.parametrize(("index", "text"), [(0, "Brakuje 1 raty"), (1, "Brakuje 2 rat ")])
async def test_compare_card_reports_missing_installments(
    client: httpx.AsyncClient,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    index: int,
    text: str,
) -> None:
    now = datetime(2026, 6, 15, 7)
    monkeypatch.setattr(service, "now", lambda: now)
    _compare_setup(service, now)
    move_payment_day_after_reprice(service.conn, 2, index, margin="1")
    assert text in (await client.get("/loan")).text


async def test_compare_card_says_when_a_reprice_is_waiting(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 6, 15, 7)
    monkeypatch.setattr(service, "now", lambda: now)
    old = old_loan(service.conn)
    make(
        service.conn,
        reference_index="POLSTR1M",
        rate_reset_date="2026-02-20",
        compare_loan_id=str(old),
    )
    history(service.conn, daily(date(2026, 1, 1), now.date()))
    page = (await client.get("/loan")).text
    assert "Kwota do dziś jest wstępna: czeka przeliczenie oprocentowania." in page


async def test_compare_card_shows_no_amount_after_manual_correction(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 6, 15, 7)
    monkeypatch.setattr(service, "now", lambda: now)
    _compare_setup(service, now)
    make(service.conn, loan_id=2, name="Nowy", margin="1", principal="50000")
    card = (await client.get("/loan")).text.split('id="loan-compare-', 1)[1].split("</section>")[0]
    assert "Kapitał kredytu zmieniono ręcznie" in card
    assert "zł" not in card.replace("(np. po nadpłacie)", "") and "cmp-svg" not in card


async def test_watch_puts_compare_days_last_and_reads_the_old_index(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: dict[str, list[date]] = {}

    async def refresh(conn: object, now: object, index: str, wanted: list[date]) -> None:
        asked[index] = wanted

    monkeypatch.setattr(wibor, "refresh", refresh)
    monkeypatch.setattr(service, "now", lambda: datetime(2026, 6, 15, 7))
    old = old_loan(service.conn)
    make(service.conn, reference_index="POLSTR1M", compare_loan_id=str(old))
    await service.watch_wibor()
    assert asked["WIBOR3M"] == [date(2026, 4, 15)]
    make(service.conn, name="Drugi", rate_reset_date="2026-03-10")
    await service.watch_wibor()
    assert asked["WIBOR3M"][-1] == date(2026, 4, 15) and len(asked["WIBOR3M"]) > 1


async def test_saving_a_compared_loan_reads_quotes_in_the_background(
    client: httpx.AsyncClient,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    started: list[bool] = []
    release = asyncio.Event()

    async def watch() -> None:
        started.append(True)
        await release.wait()  # sieć wisi, a zapis i tak odpowiada
        raise RuntimeError("brak sieci")

    monkeypatch.setattr(service, "watch_wibor", watch)
    await client.post("/loan", data={**NEW, "name": "Stary"})
    await client.post("/loan/1/archive")
    await client.post("/loan", data=NEW)
    await asyncio.sleep(0)
    assert started == []  # bez porównania nie ma po co
    resp = await client.post("/loan/2", data={**NEW, "compare_loan_id": "1"})
    assert resp.status_code == 303
    await asyncio.sleep(0)
    assert started == [True]
    release.set()
    await asyncio.sleep(0.01)
    assert "brak sieci" in caplog.text


async def test_save_during_a_quote_read_reads_again_afterwards(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    calls: list[str] = []
    running = 0

    async def slow(conn: object, now: object, index: str, wanted: object) -> None:
        nonlocal running
        running += 1
        assert running == 1  # dwa odczyty naraz nadpisałyby sobie zapis
        calls.append(index)
        await gate.wait()
        running -= 1

    monkeypatch.setattr(wibor, "refresh", slow)
    make(service.conn)
    service.watch_wibor_soon()
    await asyncio.sleep(0.01)
    service.watch_wibor_soon()
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.gather(*service._wibor_tasks)
    assert calls == ["WIBOR3M", "WIBOR3M"]


async def test_missing_reset_date_of_the_compared_loan_can_be_entered_and_fixed(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 6, 15, 7)
    monkeypatch.setattr(service, "now", lambda: now)
    old = old_loan(service.conn, rate_reset_date=None)
    new = make(service.conn, name="Nowy", compare_loan_id=str(old))
    history(service.conn, daily(date(2026, 1, 1), now.date()))
    before = loan.get(service.conn, new)
    page = (await client.get("/loan")).text
    assert "nie ma daty zmiany oprocentowania" in page
    assert f'action="{INGRESS}/loan/{new}/compare-reset"' in page

    url = f"/loan/{new}/compare-reset"
    assert (await client.post(url, data={"rate_reset_date": "2026-01-20"})).status_code == 303
    assert loan.get(service.conn, old).rate_reset_date == date(2026, 1, 20)
    assert loan.get(service.conn, new) == before
    page = (await client.get("/loan")).text
    assert "cmp-stats" in page and "nie ma daty" not in page
    assert 'value="2026-01-20"' in page  # pomyłkę da się poprawić

    for bad in ("", "wczoraj"):
        await client.post(url, data={"rate_reset_date": bad})
        assert loan.get(service.conn, old).rate_reset_date == date(2026, 1, 20)
    await client.post(url, data={"rate_reset_date": "2026-02-20"})
    assert loan.get(service.conn, old).rate_reset_date == date(2026, 2, 20)


async def test_compare_reset_without_a_comparison_changes_nothing(
    client: httpx.AsyncClient, service: Service
) -> None:
    old = old_loan(service.conn, rate_reset_date=None)
    new = make(service.conn, name="Nowy")
    response = await client.post(
        f"/loan/{new}/compare-reset", data={"rate_reset_date": "2026-01-20"}
    )
    assert response.status_code == 303
    assert loan.get(service.conn, old).rate_reset_date is None
    assert loan.get(service.conn, new).rate_reset_date is None
