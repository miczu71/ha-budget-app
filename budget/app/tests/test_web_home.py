"""Panel M13: strona główna (podsumowanie budżetu), nawigacja z menu, Status pod `/status`."""

from __future__ import annotations

import dataclasses
import sqlite3
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from budget import card, forecast, inbox, spending, stocks
from budget.categorize.rules import Conditions, TextCondition
from budget.recurring import schedule as sch
from budget.recurring import series as S
from budget.service import Service
from budget.storage import db
from budget.storage.db import now_iso
from budget.web.common import fmt_money
from budget.web.routes_home import compare_label, forecast_timeline

from .test_categorize_engine import add
from .test_flex import serie
from .test_recurring_schedule import make_event
from .test_web import INGRESS, _client
from .test_web_categorize import DAY, _seed
from .test_web_recurring import _failing_bank

__all__ = ["service"]
from .test_web import service

MONTH = DAY[:7]


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(service) as c:
        yield c


async def test_home_without_budget_invites_to_set_it(client: httpx.AsyncClient) -> None:
    page = (await client.get("/")).text
    assert "Podsumowanie" in page and "Ustaw budżet" in page
    assert f'href="{INGRESS}/budget"' in page and "Nic nie czeka na decyzję" in page


async def test_home_shows_flex_remaining(client: httpx.AsyncClient, service: Service) -> None:
    _seed(service.conn)  # elastyczne: 280
    await client.post("/budget/amount", data={"month": MONTH, "amount": "1000"})
    page = (await client.get("/")).text
    assert "Zostało na elastyczne" in page and "720,00" in page
    assert "Na dzień do końca miesiąca" in page and 'class="mark"' in page


async def test_status_is_last_in_the_menu_not_in_the_bar(client: httpx.AsyncClient) -> None:
    page = (await client.get("/")).text
    bar, menu = page.split('class="more-panel"')
    assert f"{INGRESS}/status" not in bar and f"{INGRESS}/rules" not in bar
    order = [menu.index(f'href="{INGRESS}/{p}"') for p in ("review", "rules", "bank", "status")]
    assert order == sorted(order)


async def test_status_page_moved_to_status(client: httpx.AsyncClient) -> None:
    r = await client.get("/status")
    assert r.status_code == 200 and "<h1>Status</h1>" in r.text
    assert 'class="more on"' in r.text  # aktywna strona podświetla menu


async def test_fonts_are_served_immutable(client: httpx.AsyncClient) -> None:
    for name in ("InterVariable.woff2", "SourceSerif4-latin.woff2"):
        r = await client.get(f"/static/fonts/{name}")
        assert r.status_code == 200 and "immutable" in r.headers["cache-control"]


async def test_donut_slices_legend_and_links(client: httpx.AsyncClient, service: Service) -> None:
    _seed(service.conn)  # Jedzenie 80 (id 2), Transport 200 (id 4), pensja bez kategorii
    page = (await client.get("/")).text
    assert page.count('class="slice c') == 2 and "Gdzie poszły pieniądze" in page
    assert "<title>Transport: 200,00\xa0zł (71%)</title>" in page
    assert "<title>Jedzenie: 80,00\xa0zł (29%)</title>" in page
    assert page.index('class="legend-name">Transport') < page.index('class="legend-name">Jedzenie')
    assert f'href="{INGRESS}/?month={MONTH}&cat=4"' in page  # kategoria schodzi w głąb (E4)
    assert '<span class="donut-total">280,00' in page  # środek: suma wydatków miesiąca


async def test_uncategorized_slice_links_to_review(
    client: httpx.AsyncClient, service: Service
) -> None:
    _seed(service.conn)
    from .test_categorize_engine import add

    add(service.conn, "-40.00", "card", "SKLEP ABC XYZ", day=DAY)  # bez kategorii
    page = (await client.get("/")).text
    assert "<title>Bez kategorii: 40,00\xa0zł" in page
    assert f'href="{INGRESS}/review?month={MONTH}"' in page


async def test_empty_month_has_no_donut_and_no_upcoming(client: httpx.AsyncClient) -> None:
    page = (await client.get("/?month=2020-01")).text
    assert "<h1>Styczeń 2020</h1>" in page
    assert "Brak wydatków w tym miesiącu." in page and 'class="slice' not in page
    assert "Za mało danych" in page and "Co jeszcze zejdzie" not in page
    assert f'href="{INGRESS}/?month=2020-02"' in page  # strzałka do następnego miesiąca


async def test_month_switch_and_current_month_has_no_next(
    client: httpx.AsyncClient, service: Service
) -> None:
    _seed(service.conn)
    page = (await client.get("/")).text
    first = date.today().replace(day=1)
    prev = (first - timedelta(days=1)).replace(day=1)
    assert f'href="{INGRESS}/?month={prev:%Y-%m}"' in page
    assert f"?month={(first + timedelta(days=32)):%Y-%m}" not in page  # brak przyszłości
    older = (await client.get(f"/?month={prev:%Y-%m}")).text
    assert f"<h1>{spending.month_label(prev).capitalize()}</h1>" in older
    assert f'href="{INGRESS}/?month={MONTH}"' in older  # następny = bieżący


def test_compare_label_partial_and_full_period() -> None:
    def month(prev_from: date, prev_to: date) -> spending.Month:
        return spending.Month(
            month=date(2026, 9, 1),
            prev_month=date(2026, 8, 1),
            next_month=None,
            prev_window=(prev_from, prev_to),
        )

    assert compare_label(month(date(2026, 8, 1), date(2026, 8, 6))) == "vs 1–5 sierpnia"
    assert compare_label(month(date(2026, 8, 1), date(2026, 8, 2))) == "vs 1 sierpnia"
    assert compare_label(month(date(2026, 8, 1), date(2026, 9, 1))) == "vs sierpień"


async def test_balance_tiles_show_totals_and_change(
    client: httpx.AsyncClient, service: Service
) -> None:
    _seed(service.conn)
    page = (await client.get("/")).text
    assert "Bilans miesiąca" in page
    assert '<span class="stat-label">Wydatki</span><span class="stat-value">280,00' in page
    assert '<span class="stat-label">Wpływy</span><span class="stat-value">5' in page  # 5 000,00
    assert "nowe" in page  # poprzedni okres bez danych


async def test_upcoming_payments_card(client: httpx.AsyncClient, service: Service) -> None:
    assert "Co jeszcze zejdzie" not in (await client.get("/")).text  # brak serii
    S.insert(
        service.conn,
        name="Abonament Q",
        direction="out",
        cadence="M",
        conditions=Conditions(text=(TextCondition("counterparty_name", "equals", "Q"),)),
        expected=Decimal("43.00"),
        tolerance=Decimal("5"),
        anchor_day=date.today().day,  # termin dziś = oczekiwana
        status="active",
        origin="manual",
        key=None,
    )
    page = (await client.get("/")).text
    assert "Co jeszcze zejdzie" in page and "Abonament Q" in page and "43,00" in page
    assert f'href="{INGRESS}/recurring"' in page
    prev = (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    assert "Co jeszcze zejdzie" not in (await client.get(f"/?month={prev}")).text  # tylko bieżący


async def test_recent_transactions_skip_internal_transfers(
    client: httpx.AsyncClient, service: Service
) -> None:
    _seed(service.conn)
    page = (await client.get("/")).text
    assert "Ostatnie transakcje" in page and "−200,00" in page and "5\u202f000,00" in page
    assert "700,00" not in page  # spłata karty (przelew wewnętrzny) nie wchodzi
    assert f'href="{INGRESS}/transactions?date_from={DAY}&amp;date_to=' in page


async def test_freshness_line(client: httpx.AsyncClient, service: Service) -> None:
    assert "Brak synchronizacji z bankiem" in (await client.get("/")).text
    old = (service.now() - timedelta(days=3)).isoformat()
    _sync(service.conn, old, "ok")
    page = (await client.get("/")).text
    assert "Dane z " in page and "nieświeże" in page
    _sync(service.conn, now_iso(), "partial")
    page = (await client.get("/")).text
    assert "Dane z " in page and "nieświeże" not in page


def _sync(conn: sqlite3.Connection, finished: str, status: str) -> None:
    conn.execute(
        "INSERT INTO sync_log (trigger, started_at, finished_at, status) "
        "VALUES ('schedule', ?, ?, ?)",
        (finished, finished, status),
    )


async def test_charts_render_and_there_is_no_theme_switch(
    client: httpx.AsyncClient, service: Service
) -> None:
    _seed(service.conn)
    page = (await client.get("/")).text
    assert 'class="slice c' in page and 'class="bars"' in page
    assert "data-theme" not in page and 'content="#efecea"' in page  # jeden wygląd (Monarch)
    assert "Wygląd" not in page and "/theme" not in page
    assert (await client.post("/theme", data={"theme": "neon"})).status_code in (404, 405)


# --- „Do wypłaty” (M8 E1) ----------------------------------------------------------------


def _balances(conn: sqlite3.Connection, account: str = "9136.98", debt: str = "377.67") -> None:
    conn.execute(
        "INSERT INTO account (id, kind, currency, created_at) VALUES (1, 'current', 'PLN', ?)",
        (now_iso(),),
    )
    conn.execute(
        "INSERT INTO account (id, kind, currency, created_at) VALUES (2, 'card', 'PLN', ?)",
        (now_iso(),),
    )
    at = now_iso()
    for acc, kind, amount in ((1, "ITAV", account), (2, "ITBD", debt)):
        conn.execute(
            "INSERT INTO balance_snapshot (account_id, balance_type, amount, currency, fetched_at)"
            " VALUES (?, ?, ?, 'PLN', ?)",
            (acc, kind, amount, at),
        )


def _mid_month(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    """W ostatnim dniu miesiąca horyzont prognozy kończy się dziś i nie ma kwoty „dziennie”."""
    now = datetime.now(service.tz).replace(day=10)
    monkeypatch.setattr(service, "now", lambda: now)


async def test_home_labels_multiple_accounts_in_plural(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    service.conn.execute(
        "INSERT INTO account (id, kind, currency, created_at) VALUES (3, 'current', 'PLN', ?)",
        (now_iso(),),
    )
    service.conn.execute(
        "INSERT INTO balance_snapshot (account_id, balance_type, amount, currency, fetched_at)"
        " VALUES (3, 'ITAV', '100.00', 'PLN', ?)",
        (now_iso(),),
    )
    page = (await client.get("/")).text
    assert "Rachunki " in page and "Rachunek " not in page
    assert fmt_money("9236.98", "PLN") in page


async def test_home_shows_forecast_with_card_debt_row(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mid_month(service, monkeypatch)
    _balances(service.conn)
    db.kv_set(service.conn, forecast.CARD_DEBT_KEY, True)
    page = (await client.get("/")).text
    assert "Do końca miesiąca" in page and "Starczy · zapas" in page
    for text in ("Rachunek", "karta", "Wolne dziś"):
        assert text in page
    assert "Flex <span" not in page  # prognoza nie szacuje Flexu
    assert "licząc tylko płatności cykliczne i skarbonki" in page
    for amount in ("9136.98", "377.67", "8759.31"):
        assert fmt_money(amount, "PLN") in page
    assert "poniżej" not in page and "dziennie" in page
    hero = page.split('id="payday-hero"', 1)[1].split("</section>", 1)[0]
    assert 'role="switch"' in hero and 'name="include" value="1" checked' in hero
    assert (
        'role="switch"' not in page.split('id="fc"', 1)[1]
    )  # w kafelku Prognoza przełącznika już nie ma


async def test_forecast_is_collapsed_with_result_in_summary(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    page = (await client.get("/")).text
    fold = page.split('<details class="fc-fold"', 1)[1]
    assert fold.startswith(">")  # bez atrybutu open: startuje zwinięta, bez pamięci stanu
    summary = fold.split("</summary>", 1)[0]
    assert 'class="fc-result"' in summary and "Prognoza do" in summary
    assert 'id="fc-body"' in fold.split("</summary>", 1)[1]
    assert '<details class="fc-weeks-fold"' not in page.split('id="fc-body"', 1)[0]


async def test_forecast_card_debt_switch_swaps_body_and_summary_only(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    page = (await client.get("/")).text
    form = page.split("/forecast/card-debt", 1)[1].split(">", 1)[0]
    assert 'hx-target="#payday-hero"' in form and 'hx-select="#payday-hero"' in form
    assert all(f'id="{i}"' in page for i in ("payday-hero", "fc-body", "fc-sum"))  # cele OOB
    assert 'hx-select-oob="#fc-body,#fc-sum"' in form  # <details> zostaje: rozwinięcie przeżywa


async def test_forecast_card_row_is_visible_without_debt(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn, debt="0.00")
    page = (await client.get("/")).text
    assert "karta " + fmt_money("0.00", "PLN") in page


async def test_forecast_flags_lowest_point_below_buffer(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    service.settings = service.settings.model_copy(update={"forecast_buffer": 10_000})
    page = (await client.get("/")).text
    assert "Poniżej bufora o" in page and "poniżej bufora (" in page
    assert fmt_money("10000", "PLN") in page and "Starczy" not in page


@pytest.mark.parametrize(
    ("low", "safe", "expected"),
    [
        (
            "-150.00",
            "190.00",
            ("Zabraknie", fmt_money("150.00", "PLN"), "hero-unit", fmt_money("190.00", "PLN")),
        ),
        ("-150.00", "-20.00", ("Zabraknie", "Same płatności cykliczne przekraczają")),
        ("-150.00", None, ("Zabraknie",)),
    ],
)
async def test_forecast_verdict_when_short(
    client: httpx.AsyncClient,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    low: str,
    safe: str | None,
    expected: tuple[str, ...],
) -> None:
    _balances(service.conn)
    real = forecast.build

    def short(*args: object, **kwargs: object) -> forecast.Forecast | None:
        fc = real(*args, **kwargs)  # type: ignore[arg-type]
        assert fc is not None
        return dataclasses.replace(
            fc, low=Decimal(low), safe_per_day=None if safe is None else Decimal(safe)
        )

    monkeypatch.setattr(forecast, "build", short)
    page = (await client.get("/")).text
    for text in expected:
        assert text in page
    assert "Starczy" not in page
    assert ("hero-unit" in page) is (safe is not None and Decimal(safe) > 0)  # „X zł dziennie”


def _days(*balances: str) -> list[tuple[date, Decimal]]:
    return [(date(2026, 10, 4 + i), Decimal(b)) for i, b in enumerate(balances)]


def test_forecast_timeline_shows_balance_once_per_day_and_marks_the_low_day() -> None:
    fc = forecast.Forecast(
        payday=None,
        payday_series=None,
        horizon_end=date(2026, 10, 6),
        days=_days("900", "780", "1080"),
        events=[make_event(7, 5, "-100"), make_event(8, 5, "-20"), make_event(9, 6, "300")],
        low=Decimal(780),
        low_day=date(2026, 10, 5),
    )
    rows = forecast_timeline(fc)
    assert [(r.event.due.series.id if r.event else None, r.balance, r.low) for r in rows] == [
        (7, None, False),
        (8, Decimal(780), True),
        (9, Decimal(1080), False),
    ]


def test_forecast_timeline_adds_a_row_when_flex_alone_makes_the_low() -> None:
    fc = forecast.Forecast(
        payday=None,
        payday_series=None,
        horizon_end=date(2026, 10, 6),
        days=_days("900", "700", "650"),
        events=[make_event(7, 4, "-100"), make_event(9, 6, "300")],
        low=Decimal(650),
        low_day=date(2026, 10, 6),
    )
    rows = forecast_timeline(fc)
    assert [(r.day.day, r.event is None, r.low) for r in rows] == [
        (4, False, False),
        (6, False, True),  # zdarzenie w dniu dna: bez dodatkowego wiersza
    ]
    fc = dataclasses.replace(
        fc,
        days=_days("900", "700", "650", "600", "950"),
        events=[make_event(7, 4, "-100"), make_event(9, 8, "300")],
        low_day=date(2026, 10, 5),
    )
    assert [(r.day.day, r.event is None, r.low) for r in forecast_timeline(fc)] == [
        (4, False, False),
        (5, True, True),
        (8, False, False),
    ]


async def _page_with(
    client: httpx.AsyncClient,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    **changes: object,
) -> str:
    _balances(service.conn)
    real = forecast.build

    def patched(*args: object, **kwargs: object) -> forecast.Forecast | None:
        fc = real(*args, **kwargs)  # type: ignore[arg-type]
        assert fc is not None
        return dataclasses.replace(fc, **changes)  # type: ignore[arg-type]

    monkeypatch.setattr(forecast, "build", patched)
    return (await client.get("/")).text


async def test_forecast_shows_one_chronological_list_with_links_and_low_row(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = await _page_with(
        client,
        service,
        monkeypatch,
        days=_days("900", "780", "1080"),
        events=[
            make_event(7, 5, "-100", sch.LATE),
            make_event(8, 5, "-20"),
            make_event(9, 6, "300"),
        ],
        low=Decimal(780),
        low_day=date(2026, 10, 5),
    )
    assert 'class="fc-more"' not in page and "serie do wypłaty" not in page
    assert page.count('class="rows fc-list"') == 1 and "fc-rest" not in page
    assert f'href="{INGRESS}/recurring/7"' in page and f'href="{INGRESS}/recurring/9"' in page
    assert page.count('class="fc-low-row"') == 1 and "spóźniona" in page
    assert page.count('class="row-bal') == 2  # raz na dzień ze zdarzeniami
    assert 'class="fc-zone"' not in page and page.count("fc-mark-") >= 3


@pytest.mark.parametrize(
    ("low_day", "fold"),
    [(5, '<details class="fc-rest">'), (9, '<details class="fc-rest" open>')],
)
async def test_forecast_list_folds_rows_past_eight_and_opens_for_the_low_row(
    client: httpx.AsyncClient,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    low_day: int,
    fold: str,
) -> None:
    events = [make_event(i, 4 + i // 2, "-10") for i in range(1, 11)]
    page = await _page_with(
        client,
        service,
        monkeypatch,
        days=_days(*["900"] * 8),
        events=events,
        low_day=date(2026, 10, low_day),
    )
    assert page.count('class="rows fc-list"') == 2 and "pozostałe (2)" in page
    assert fold in page  # dno poza zwiniętą częścią: zwinięte; w niej: otwarte


async def test_forecast_hidden_without_balances_and_in_past_months(
    client: httpx.AsyncClient, service: Service
) -> None:
    assert "Wolne dziś" not in (await client.get("/")).text
    _balances(service.conn)
    prev = spending.add_months(date.today().replace(day=1), -1)
    assert "Wolne dziś" not in (await client.get(f"/?month={prev:%Y-%m}")).text


async def test_forecast_failure_does_not_break_home(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    _balances(service.conn)

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(forecast, "build", boom)
    resp = await client.get("/")
    assert resp.status_code == 200 and "Zadłużenie karty" not in resp.text


async def test_card_debt_checkbox_is_remembered(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    page = (await client.get("/")).text
    assert 'name="include" value="1" checked' not in page and "nie odjęta" in page  # domyślnie
    assert fmt_money("9136.98", "PLN") in page  # wolne środki bez odjęcia karty
    resp = await client.post("/forecast/card-debt", data={"include": "1"})
    assert resp.status_code == 303 and forecast.include_card_debt(service.conn)
    page = (await client.get("/")).text
    assert 'name="include" value="1" checked' in page and "nie odjęta" not in page
    resp = await client.post("/forecast/card-debt", data={})  # odznaczony checkbox nic nie wysyła
    assert resp.status_code == 303 and not forecast.include_card_debt(service.conn)


async def test_bell_and_service_report_forecast_shortfall(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    assert service.forecast() is not None
    assert "forecast_low" not in [i.kind for i in service.inbox()]
    service.settings = service.settings.model_copy(update={"forecast_buffer": 1_000_000})
    assert "forecast_low" in [i.kind for i in service.inbox()]
    assert "Prognoza: wolne środki poniżej bufora" in (await client.get("/inbox")).text


async def test_inbox_dismiss_hides_card_and_restore_brings_it_back(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    service.settings = service.settings.model_copy(update={"forecast_buffer": 1_000_000})
    card = next(i for i in service.inbox() if i.kind == "forecast_low")
    assert "/inbox/dismiss" in (await client.get("/inbox")).text
    resp = await client.post("/inbox/dismiss", data={"key": card.key, "back": "/"})
    assert resp.status_code == 303
    assert "forecast_low" not in [i.kind for i in service.inbox()]
    assert "forecast_low" in [i.kind for i in service.inbox_all()]
    page = (await client.get("/inbox")).text
    assert card.title not in page and "Przywróć ukryte (1)" in page
    await client.post("/inbox/restore")
    assert "forecast_low" in [i.kind for i in service.inbox()]
    assert "Przywróć ukryte" not in (await client.get("/inbox")).text


async def test_inbox_delete_removes_card_for_good(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    service.settings = service.settings.model_copy(update={"forecast_buffer": 1_000_000})
    card = next(i for i in service.inbox() if i.kind == "forecast_low")
    assert "/inbox/delete" in (await client.get("/inbox")).text
    resp = await client.post("/inbox/delete", data={"key": card.key, "back": "/"})
    assert resp.status_code == 303
    assert "forecast_low" not in [i.kind for i in service.inbox()]
    page = (await client.get("/inbox")).text
    assert card.title not in page and "Przywróć ukryte" not in page  # usunięta ≠ ukryta
    await client.post("/inbox/restore")
    assert "forecast_low" not in [i.kind for i in service.inbox()]
    assert "forecast_low" in [i.kind for i in service.inbox_all()]


async def test_inbox_error_cards_cannot_be_deleted(
    client: httpx.AsyncClient, service: Service
) -> None:
    _failing_bank(service.conn)
    service.conn.commit()
    err = next(i for i in service.inbox_all() if i.kind.startswith("sync_failures:"))
    assert err.severity == "error"
    page = (await client.get("/inbox")).text
    assert err.title in page and "/inbox/delete" not in page
    resp = await client.post("/inbox/delete", data={"key": err.key, "back": "/inbox"})
    assert resp.status_code == 303
    assert err.key in [i.key for i in service.inbox()]


def test_inbox_delete_survives_dismiss_pruning(service: Service) -> None:
    gone = inbox.Item("promo_wait", "Profit: czekam na regulamin edycji 77", 1, "/piggy")
    other = inbox.Item("series_proposed", "Nowe płatności cykliczne", 1, "/recurring")
    inbox.delete(service.conn, gone.key)
    inbox.dismiss(service.conn, other.key, [other])  # „gone” nie istnieje, a usunięcie zostaje
    assert inbox.visible(service.conn, [gone, other]) == []


def test_inbox_dismiss_is_per_title_and_forgets_gone_cards(service: Service) -> None:
    old = inbox.Item("promo_wait", "Profit: czekam na regulamin edycji 77", 1, "/piggy")
    new = inbox.Item("promo_wait", "Profit: czekam na regulamin edycji 78", 1, "/piggy")
    inbox.dismiss(service.conn, old.key, [old])
    assert inbox.visible(service.conn, [old]) == []
    assert inbox.visible(service.conn, [new]) == [new]  # nowy tytuł = nowa karta
    inbox.dismiss(service.conn, new.key, [new])  # „77” już nie istnieje → wypada z listy
    assert db.kv_get(service.conn, inbox.DISMISSED_KEY) == [new.key]


async def test_service_forecast_is_none_without_balances(service: Service) -> None:
    assert service.forecast() is None and service.inbox() == []


def _order(page: str, *titles: str) -> list[str]:
    return sorted(titles, key=page.index)


async def test_layout_order_and_hidden_tiles_apply_to_home(client: httpx.AsyncClient) -> None:
    page = (await client.get("/")).text
    assert _order(page, "Ostatnie transakcje", "Bilans miesiąca") == [
        "Bilans miesiąca",
        "Ostatnie transakcje",
    ]
    for _ in range(7):  # z pozycji 11 przed „Bilans” (4)
        await client.post("/layout/move", data={"key": "recent", "delta": "-1"})
    await client.post("/layout/toggle", data={"key": "inbox"})
    page = (await client.get("/")).text
    assert _order(page, "Ostatnie transakcje", "Bilans miesiąca") == [
        "Ostatnie transakcje",
        "Bilans miesiąca",
    ]
    assert "Nic nie czeka na decyzję" not in page and "Edytuj układ" in page


async def test_layout_edit_mode_lists_tiles_and_posts_redirect_without_htmx(
    client: httpx.AsyncClient,
) -> None:
    page = (await client.get("/?edit=1")).text
    assert 'id="layout"' in page and "Przywróć domyślny" in page and "home-grid" not in page
    r = await client.post("/layout/toggle", data={"key": "card"})
    assert r.status_code == 303 and r.headers["location"] == f"{INGRESS}/?edit=1"
    assert "(ukryty)" in (await client.get("/?edit=1")).text


async def test_layout_htmx_returns_partial_and_reset_restores(client: httpx.AsyncClient) -> None:
    r = await client.post("/layout/toggle", data={"key": "months"}, headers={"hx-request": "true"})
    assert r.status_code == 200 and r.text.lstrip().startswith("<section") and "(ukryty)" in r.text
    r = await client.post("/layout/reset", headers={"hx-request": "true"})
    assert "(ukryty)" not in r.text


async def test_layout_rejects_unknown_key_and_bad_delta(client: httpx.AsyncClient) -> None:
    assert (await client.post("/layout/toggle", data={"key": "nope"})).status_code == 400
    assert (
        await client.post("/layout/move", data={"key": "recent", "delta": "5"})
    ).status_code == 400


async def test_payday_date_is_validated_saved_and_reset(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "now", lambda: datetime(2026, 10, 9, 12, tzinfo=service.tz))
    form = {"series": "5", "month": "2026-10"}
    for bad in ("2026-11-02", "2026-10-09", "nie-data"):  # inny miesiąc, dziś, śmieci
        resp = await client.post("/forecast/payday-date", data={**form, "day": bad})
        assert resp.status_code == 303 and sch.overrides_from_db(service.conn) == {}
    await client.post("/forecast/payday-date", data={**form, "day": "2026-10-23"})
    assert sch.overrides_from_db(service.conn) == {(5, "2026-10"): date(2026, 10, 23)}
    await client.post("/forecast/payday-date", data={**form, "reset": "1"})
    assert sch.overrides_from_db(service.conn) == {}
    resp = await client.post("/forecast/payday-date", data={**form, "month": "x", "day": ""})
    assert resp.status_code == 400


async def test_forecast_card_offers_payday_date_and_marks_manual(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    sid = serie(service.conn, "pensja", "9000.00", direction="in")
    fc = service.forecast()
    assert fc is not None and fc.payday is not None and fc.payday_series_id == sid
    page = (await client.get("/")).text
    assert 'name="day"' in page and "data ręczna" not in page
    sch.set_override(service.conn, sid, fc.payday.replace(day=1), fc.payday)
    page = (await client.get("/")).text
    assert "(data ręczna)" in page and "wróć do dnia z serii" in page


async def test_with_balances_hero_counts_to_payday_and_month_is_a_tile(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mid_month(service, monkeypatch)
    _balances(service.conn)
    await client.post("/budget/amount", data={"month": MONTH, "amount": "1000"})
    page = (await client.get("/")).text
    hero = page.index("payday-hero")
    assert "dziennie" in page[hero:] and 'href="#fc"' in page
    assert hero < page.index("home-grid") < page.index("Zostało na elastyczne")
    await client.post("/layout/toggle", data={"key": "month"})
    assert "Zostało na elastyczne" not in (await client.get("/")).text


def _left_line(page: str) -> str:
    return page[page.index('class="hero-left"') :].split("</p>", 1)[0]


async def test_hero_shows_left_above_planned(client: httpx.AsyncClient, service: Service) -> None:
    _balances(service.conn)
    fc = service.forecast()
    assert fc is not None and fc.at_payday > 0 and fc.payday is None
    line = _left_line((await client.get("/")).text)
    assert "Ponad zaplanowane do końca miesiąca" in line
    assert f'<strong class="pos">{fmt_money(fc.at_payday, "PLN")}</strong>' in line


async def test_hero_left_above_planned_is_red_when_negative(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn, account="10.00")
    db.kv_set(service.conn, forecast.CARD_DEBT_KEY, True)
    fc = service.forecast()
    assert fc is not None and fc.at_payday < 0
    line = _left_line((await client.get("/")).text)
    assert f'<strong class="neg">{fmt_money(fc.at_payday, "PLN")}</strong>' in line


async def test_past_month_keeps_monthly_hero(client: httpx.AsyncClient, service: Service) -> None:
    _balances(service.conn)
    prev = (date.fromisoformat(DAY) - timedelta(days=1)).strftime("%Y-%m")
    page = (await client.get(f"/?month={prev}")).text
    assert "payday-hero" not in page


async def test_hero_shows_spending_since_last_payday(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    serie(service.conn, "pensja", "9000.00", direction="in")
    day = (date.today() - timedelta(days=2)).isoformat()
    add(service.conn, "9000.00", "transfer_in", "pensja", "ODBIORCA pensja", day=day)
    add(service.conn, "-80.00", day=date.today().isoformat())
    page = (await client.get("/")).text
    hero = page[page.index("payday-hero") : page.index("home-grid")]
    assert "Od wypłaty" in hero and fmt_money("80.00", "PLN") in hero and "flex-bar" in hero


async def test_balance_tiles_above_hero_with_links(
    client: httpx.AsyncClient, service: Service
) -> None:
    assert "bal-tiles" not in (await client.get("/")).text  # bez sald
    _balances(service.conn)
    page = (await client.get("/")).text
    tiles = page[page.index("bal-tiles") : page.index("flex-hero")]
    assert "bal-tiles" in page and page.index("bal-tiles") < page.index("flex-hero")
    for text in ("Konto", "Karta", "Oszczędności"):
        assert text in tiles
    assert fmt_money("9136.98", "PLN", whole=True) in tiles
    assert fmt_money("377.67", "PLN", whole=True) in tiles
    for href in ("/transactions", "/card", "/piggy"):
        assert f'href="{INGRESS}{href}"' in tiles


async def test_card_tile_shows_debt_as_minus_and_overpayment_as_plus(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    page = (await client.get("/")).text
    tile = page[page.index('bal-label">Karta') :][:200]
    assert 'bal-value neg">−378' in tile  # zadłużenie 377,67 → minus, czerwone
    service.conn.execute("DELETE FROM balance_snapshot WHERE account_id = 2")
    at = now_iso()
    for kind, amount in (("ITBD", "0.00"), ("ITAV", "5100.00")):
        service.conn.execute(
            "INSERT INTO balance_snapshot (account_id, balance_type, amount, currency, fetched_at)"
            " VALUES (2, ?, ?, 'PLN', ?)",
            (kind, amount, at),
        )
    card.set_limit(service.conn, "5000")  # ITAV ponad limit = nadpłata 100 zł
    add(  # zwrot na kartę tłumaczy nadpłatę (bez wpływów limit uchodzi za zaniżony)
        service.conn, "150.00", "card_refund", "ZWROT", day=date.today().isoformat(), account=2
    )
    page = (await client.get("/")).text
    tile = page[page.index('bal-label">Karta') :][:200]
    assert 'bal-value pos">+100' in tile


async def test_balance_tiles_absent_in_past_months(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    prev = spending.add_months(date.today().replace(day=1), -1)
    assert "bal-tiles" not in (await client.get(f"/?month={prev:%Y-%m}")).text


async def test_balance_tiles_list_piggies_in_savings_tile(
    client: httpx.AsyncClient, service: Service
) -> None:
    from .test_piggy import make

    _balances(service.conn)
    make(service.conn, name="Nabu", opening_balance="150")
    page = (await client.get("/")).text
    tile = page[page.index("bal-has-pop") : page.index("flex-hero")]
    assert "w tym skarbonki" in tile and fmt_money("150", "PLN") in tile
    assert "bal-pop" in tile and "Nabu" in tile


async def test_inbox_delete_ignores_a_key_that_is_not_a_visible_card(
    client: httpx.AsyncClient, service: Service
) -> None:
    resp = await client.post("/inbox/delete", data={"key": "stale:nope", "back": "/inbox"})
    assert resp.status_code in (302, 303)
    assert "stale:nope" not in (db.kv_get(service.conn, inbox.DELETED_KEY) or [])


async def test_home_hero_compares_period_with_year_ago(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    conn = service.conn
    first = service.now().date().replace(day=1)  # wypłata 1. dnia bieżącego miesiąca
    year_ago = first.replace(year=first.year - 1)
    mine = serie(conn, "pensja", "9000.00", direction="in")
    db.kv_set(conn, forecast.PAYDAY_KEY, mine)
    add(conn, "9000.00", "transfer_in", "pensja", "ODBIORCA pensja", day=year_ago.isoformat())
    add(conn, "-200.00", day=year_ago.isoformat())  # rok temu, w dniu wypłaty (zawsze w oknie)
    add(conn, "9000.00", "transfer_in", "pensja", "ODBIORCA pensja", day=first.isoformat())
    add(conn, "-120.00", day=first.isoformat())  # od bieżącej wypłaty
    page = (await client.get("/")).text
    assert f"Od wypłaty {first:%d.%m} wydane" in page
    assert "mniej niż rok temu po" in page


# --- kafelek „Akcje” (M32 E9) ------------------------------------------------------------


def _holding(conn: sqlite3.Connection, fetched_at: datetime | None = None) -> None:
    db.kv_set(
        conn,
        stocks.KEY,
        {
            "market_value": "12000.50",
            "unvested_qty": "10",
            "price": "100.00",
            "next_vest": "2026-12-01",
            "next_vest_qty": "5",
            "fetched_at": (fetched_at or datetime.now().astimezone()).isoformat(),
        },
    )


async def test_stocks_tile_shows_only_vested_value(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    _holding(service.conn)
    page = (await client.get("/")).text
    assert '<span class="bal-label">Akcje</span><span class="bal-value">' in page
    assert "zawiązanie" not in page and "niezawiązane" not in page  # sama kwota wolnych akcji
    assert "nieaktualne" not in page


async def test_stocks_tile_hidden_without_data(client: httpx.AsyncClient, service: Service) -> None:
    _balances(service.conn)
    page = (await client.get("/")).text
    assert '<span class="bal-label">Konto</span>' in page
    assert 'bal-label">Akcje' not in page


async def test_stocks_tile_stale_value_has_no_note(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    _holding(service.conn, datetime.now().astimezone() - timedelta(days=10))
    page = (await client.get("/")).text
    assert 'bal-label">Akcje' in page and "nieaktualne" not in page


async def test_spending_title_has_month_locative_and_no_toggle_without_payday(
    client: httpx.AsyncClient, service: Service
) -> None:
    _seed(service.conn)
    page = (await client.get("/")).text
    assert f"Gdzie poszły pieniądze w {spending.month_locative(date.today())}" in page
    assert "Od ostatniej wypłaty" not in page
    assert spending.month_locative(date(2026, 10, 1)) == "październiku"


async def test_spending_since_payday_fragment_narrows_the_window(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    serie(service.conn, "pensja", "9000.00", direction="in")
    today = date.today()
    add(
        service.conn,
        "9000.00",
        "transfer_in",
        "pensja",
        "ODBIORCA pensja",
        day=(today - timedelta(days=2)).isoformat(),
    )
    add(service.conn, "-500.00", day=(today - timedelta(days=9)).isoformat())  # przed wypłatą
    add(service.conn, "-80.00", day=today.isoformat())
    page = (await client.get("/")).text
    assert "Od ostatniej wypłaty" in page and "Gdzie poszły pieniądze od " in page  # domyślnie
    month = (await client.get("/home/spending?since_payday=0")).text
    assert "Gdzie poszły pieniądze w " in month
    frag = (await client.get("/home/spending")).text
    assert "<html" not in frag and "Gdzie poszły pieniądze od " in frag
    assert fmt_money("80.00", "PLN") in frag and fmt_money("500.00", "PLN") not in frag
    assert "vs 3 dni wcześniej" in frag
    past = spending.add_months(today.replace(day=1), -1)
    old = (await client.get(f"/home/spending?month={past:%Y-%m}&since_payday=1")).text
    assert "Od ostatniej wypłaty" not in old and "Gdzie poszły pieniądze w " in old


async def test_since_payday_card_explains_hero_and_links_the_same_period(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    serie(service.conn, "pensja", "9000.00", direction="in")
    today = date.today()
    payday = today - timedelta(days=2)
    add(service.conn, "9000.00", "transfer_in", "pensja", "ODBIORCA pensja", day=payday.isoformat())
    add(service.conn, "-500.00", day=(today - timedelta(days=9)).isoformat())  # przed wypłatą
    add(service.conn, "-80.00", day=today.isoformat())
    frag = (await client.get("/home/spending")).text
    assert "W tym wydatki elastyczne" in frag
    assert f'href="{INGRESS}/spending?since_payday=1"' in frag
    assert "W tym wydatki" not in (await client.get("/home/spending?since_payday=0")).text
    page = (await client.get("/spending?since_payday=1")).text
    assert f"Wydatki — od {payday.day} " in page
    assert fmt_money("80.00", "PLN") in page and fmt_money("500.00", "PLN") not in page
    assert f"/spending?month={today:%Y-%m}" in page  # powrót do miesiąca
    month = (await client.get("/spending")).text
    assert "Wydatki — od " not in month


async def test_spending_page_since_payday_without_payday_shows_the_month(
    client: httpx.AsyncClient, service: Service
) -> None:
    _seed(service.conn)
    page = (await client.get("/spending?since_payday=1")).text
    assert "Wydatki — od " not in page and "Wydatki — " in page


def _drill_seed(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO account (id, kind, currency, display_name, created_at) "
        "VALUES (1, 'current', 'PLN', 'Rachunek', ?)",
        (now_iso(),),
    )
    add(conn, "-120.00", "card", "ORLEN STACJA 1 XYZ", day=DAY, category_id=130)  # Paliwo
    add(conn, "-30.00", "card", "SKLEP X XYZ", day=DAY, category_id=131)  # Komunikacja
    add(conn, "-50.00", "card", "SKLEP Y XYZ", day=DAY, category_id=110)  # Spożywcze


async def test_drill_level2_lists_subcategories_with_crumbs(
    client: httpx.AsyncClient, service: Service
) -> None:
    _drill_seed(service.conn)
    frag = (await client.get(f"/home/spending?month={MONTH}&cat=4")).text
    assert "<html" not in frag and 'class="crumbs"' in frag
    assert 'aria-current="page"' in frag and "Wszystkie" in frag
    assert f'hx-get="{INGRESS}/home/spending?month={MONTH}&amp;cat=4&amp;sub=130"' in frag
    assert "Zobacz transakcje" in frag and f"/transactions?category=4&amp;date_from={DAY}" in frag
    assert '<span class="donut-total">150,00' in frag  # środek: kwota kategorii (120 + 30)
    assert "% wydatków" in frag


async def test_drill_level3_groups_by_merchant(client: httpx.AsyncClient, service: Service) -> None:
    _drill_seed(service.conn)
    frag = (await client.get(f"/home/spending?month={MONTH}&cat=4&sub=130")).text
    assert 'class="crumbs"' in frag and "Orlen" in frag
    assert f"/transactions?category=130&amp;q=Orlen&amp;date_from={DAY}" in frag
    assert f'hx-get="{INGRESS}/home/spending?month={MONTH}&amp;cat=4"' in frag  # wstecz


async def test_invalid_drill_falls_back_to_level1(
    client: httpx.AsyncClient, service: Service
) -> None:
    _drill_seed(service.conn)
    for query in (
        "cat=abc",
        "cat=%C2%B2",
        f"cat={'1' * 5000}",
        "cat=99999",
        "cat=130",
    ):
        r = await client.get(f"/home/spending?month={MONTH}&{query}")
        assert r.status_code == 200 and 'class="crumbs"' not in r.text, query
    lvl1 = (await client.get(f"/home/spending?month={MONTH}&cat=abc")).text
    assert 'class="crumbs"' not in lvl1 and "Wszystkie kategorie i podkategorie" in lvl1
    bad_sub = (await client.get(f"/home/spending?month={MONTH}&cat=4&sub=999")).text
    assert "Orlen" not in bad_sub and 'class="crumbs"' in bad_sub


async def test_drill_keeps_since_payday_period(client: httpx.AsyncClient, service: Service) -> None:
    _balances(service.conn)
    serie(service.conn, "pensja", "9000.00", direction="in")
    today = date.today()
    payday = (today - timedelta(days=2)).isoformat()
    add(service.conn, "9000.00", "transfer_in", "pensja", "ODBIORCA pensja", day=payday)
    add(service.conn, "-80.00", "card", "ORLEN STACJA", day=today.isoformat(), category_id=130)
    frag = (await client.get("/home/spending?since_payday=1&cat=4")).text
    assert f"date_from={payday}" in frag and "since_payday=1" in frag
    sub_get = f"{INGRESS}/home/spending?month={MONTH}&amp;since_payday=1&amp;cat=4&amp;sub=130"
    assert f'hx-get="{sub_get}"' in frag


async def test_level1_hx_only_on_category_slices(
    client: httpx.AsyncClient, service: Service
) -> None:
    _drill_seed(service.conn)
    add(service.conn, "-40.00", "card", "SKLEP ABC XYZ", day=DAY)  # bez kategorii
    page = (await client.get("/")).text
    drill_get = f'hx-get="{INGRESS}/home/spending?month={MONTH}&amp;cat='
    assert page.count(drill_get) == 4  # 2 × (wycinek + legenda)
    assert f'href="{INGRESS}/review?month={MONTH}"' in page
    assert f'hx-get="{INGRESS}/home/spending?month={MONTH}&amp;cat=4"' in page
    assert (
        page.count('hx-on:click="event.preventDefault()"') == 2
    )  # SVG <a> nie jest HTMLAnchorElement


async def test_drill_level3_since_payday_window_and_center_matches_slices(
    client: httpx.AsyncClient, service: Service
) -> None:
    _balances(service.conn)
    serie(service.conn, "pensja", "9000.00", direction="in")
    today = date.today()
    payday = (today - timedelta(days=2)).isoformat()
    add(service.conn, "9000.00", "transfer_in", "pensja", "ODBIORCA pensja", day=payday)
    add(service.conn, "-80.00", "card", "ORLEN NOWY", day=today.isoformat(), category_id=130)
    add(
        service.conn,
        "-500.00",
        "card",
        "ORLEN STARY",
        day=(today - timedelta(days=9)).isoformat(),
        category_id=130,
    )
    add(service.conn, "15.00", "card_refund", "ORLEN ZWROT", day=today.isoformat(), category_id=130)
    frag = (await client.get("/home/spending?since_payday=1&cat=4&sub=130")).text
    assert "Orlen" in frag and "500,00" not in frag  # stary zakup poza oknem
    assert f"date_from={payday}" in frag
    assert f'hx-get="{INGRESS}/home/spending?month={MONTH}&amp;since_payday=1&amp;cat=4"' in frag
    assert '<span class="donut-total">80,00' in frag  # zwrot i stare zakupy nie rozjeżdżają środka


async def test_drill_level3_without_purchases_says_so(
    client: httpx.AsyncClient, service: Service
) -> None:
    _drill_seed(service.conn)
    add(service.conn, "-9.00", "card", "OBCA", day=DAY, category_id=131, currency="EUR")
    add(service.conn, "-1.00", "card", "SKLEP Q XYZ", day=DAY, category_id=131)
    service.conn.execute("DELETE FROM txn WHERE description LIKE 'SKLEP X%'")
    frag = (await client.get(f"/home/spending?month={MONTH}&cat=4&sub=131")).text
    assert '<span class="donut-total">1,00' in frag  # EUR (9,00) pominięte, środek = tylko PLN
    service.conn.execute("DELETE FROM txn WHERE description LIKE 'SKLEP Q%'")
    empty = (await client.get(f"/home/spending?month={MONTH}&cat=4&sub=131")).text
    assert "Brak wydatków" not in empty


async def test_drill_level3_merchant_count_suffix_and_nameless_link(
    client: httpx.AsyncClient, service: Service
) -> None:
    _drill_seed(service.conn)
    add(service.conn, "-20.00", "card", "ORLEN STACJA 2 ABC", day=DAY, category_id=130)
    add(service.conn, "-5.00", "card", "", None, day=DAY, category_id=130)
    frag = (await client.get(f"/home/spending?month={MONTH}&cat=4&sub=130")).text
    assert "Orlen ×2" in frag and "— ×" not in frag  # sufiks tylko przy count > 1
    assert f"/transactions?category=130&amp;q=Orlen&amp;date_from={DAY}" in frag
    assert "q=%E2%80%94" not in frag  # grupa bez nazwy linkuje do całej podkategorii


async def test_week_with_more_refunds_than_spending(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    _balances(service.conn)
    real = forecast.build
    week = forecast.Week(
        date(2026, 10, 12), date(2026, 10, 18), forecast.NOW, Decimal(-50), Decimal(200)
    )

    def refunded(*args: object, **kwargs: object) -> forecast.Forecast | None:
        fc = real(*args, **kwargs)  # type: ignore[arg-type]
        assert fc is not None
        return dataclasses.replace(fc, weeks=[week])

    monkeypatch.setattr(forecast, "build", refunded)
    page = (await client.get("/")).text
    assert "zwroty przewyższają wydatki o" in page and fmt_money("50", "PLN") in page
    assert "zostało " + fmt_money("250", "PLN") in page and fmt_money("-50", "PLN") not in page
    assert "width: -" not in page and "width:-" not in page


async def test_drill_loan_group_links_to_the_whole_subcategory(
    client: httpx.AsyncClient, service: Service
) -> None:
    _drill_seed(service.conn)
    add(service.conn, "-10.00", "card", "Installment Loan Repayment", day=DAY, category_id=130)
    frag = (await client.get(f"/home/spending?month={MONTH}&cat=4&sub=130")).text
    assert "Rata kredytu" in frag and "q=Rata" not in frag
