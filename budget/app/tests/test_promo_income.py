"""M41 E4: warunek wpływu miesięcznego (`income_month`) i nagroda z terminem (`reward`)."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from decimal import Decimal

import pytest

from budget import inbox, promo_track, summary
from budget import ledger as book
from budget.piggy import PiggyError
from budget.service import Service
from budget.snapshot import Snapshot

from .test_categorize_engine import add, conn
from .test_promo_cashless import ACC, BANK, WAW, ledger
from .test_web import _client, service

__all__ = ["conn", "ledger", "service"]

START, END = date(2026, 1, 1), date(2027, 6, 30)
OWN = "PL11999900000000000000000001"  # konto Banku A
SAVE = "99999900000000000000000002"  # oszczędnościowe w tym samym banku


def money_in(
    c: sqlite3.Connection,
    day: str,
    amount: str = "1000.00",
    kind: str = "transfer_in",
    account: int = ACC,
    **extra: object,
) -> int:
    return add(c, amount, kind, day=day, account=account, description=f"Wpływ {day}", **extra)


def income(c: sqlite3.Connection, target: str = "1000", end: date = END) -> int:
    return promo_track.start_edition(c, BANK, "Wymóg wpływu", START, end, target, "income_month")


def reward(c: sqlite3.Connection, target: str = "300", end: date = date(2026, 6, 30)) -> int:
    return promo_track.start_edition(c, BANK, "Nagroda", START, end, target, "reward")


def only(c: sqlite3.Connection, today: date) -> promo_track.Track:
    (t,) = promo_track.tracks(c, today=today)
    return t


def progress(c: sqlite3.Connection, today: date) -> Decimal | None:
    return only(c, today).conditions[0].progress


def bell(c: sqlite3.Connection, day: date) -> list[inbox.Item]:
    now = datetime(day.year, day.month, day.day, 8, tzinfo=WAW)
    return [
        i for i in inbox.items(Snapshot(c), now, inbox.BalanceMemo()) if i.kind.startswith("promo")
    ]


def due(c: sqlite3.Connection, day: date) -> list[summary.Message]:
    return summary.promo_track_messages(c, day)


# --- licznik wpływu --------------------------------------------------------------------------


def test_income_month_sums_this_month_on_bank_current_accounts(
    ledger: sqlite3.Connection,
) -> None:
    income(ledger)
    money_in(ledger, "2026-02-28", "50.00")  # poprzedni miesiąc
    money_in(ledger, "2026-03-02", "400.00")
    money_in(ledger, "2026-03-03", "100.00", "other")
    money_in(ledger, "2026-03-04", "70.00", account=1)  # inny bank
    money_in(ledger, "2026-03-05", "80.00", "card_refund")  # zwrot to nie wpływ
    money_in(ledger, "2026-03-06", "90.00", status="PDNG")
    t = only(ledger, date(2026, 3, 10))
    assert t.conditions[0].progress == Decimal("500.00") and not t.conditions[0].met
    money_in(ledger, "2026-03-11", "500.00")
    t = only(ledger, date(2026, 3, 12))
    assert t.conditions[0].met
    assert not t.met  # warunek co miesiąc nigdy nie daje „odbierz premię”
    assert promo_track.register([t]) == (0, 0)


def test_income_month_counts_transfer_from_other_bank_not_from_same(
    ledger: sqlite3.Connection,
) -> None:
    income(ledger)
    ledger.execute("UPDATE account SET iban = ? WHERE id = ?", (OWN, ACC))
    ledger.execute(
        "INSERT INTO account (id, kind, currency, created_at, bank) "
        "VALUES (4, 'current', 'PLN', '2026-01-01T00:00:00', ?)",
        (BANK,),
    )
    # przelew własny z innego banku: sparowany, liczy się
    add(ledger, "-300.00", "transfer_out", day="2026-03-02", account=1, transfer_group="a")
    money_in(ledger, "2026-03-02", "300.00", transfer_group="a")
    # z drugiego konta tego samego banku: nie liczy się
    add(ledger, "-200.00", "transfer_out", day="2026-03-03", account=4, transfer_group="b")
    money_in(ledger, "2026-03-03", "200.00", transfer_group="b")
    # z własnego numeru tego banku bez drugiej strony w księdze: nie liczy się
    money_in(ledger, "2026-03-04", "150.00", counterparty_account=OWN)
    ledger.execute(
        "INSERT INTO savings_account (name, account_number, opening_date, created_at) "
        "VALUES ('Cel', ?, '2026-01-01', '2026-01-01T00:00:00')",
        (SAVE,),
    )
    ledger.execute("UPDATE account SET iban = ? WHERE id = 4", ("PL22999900000000000000000003",))
    money_in(ledger, "2026-03-05", "120.00", counterparty_account=SAVE)
    assert progress(ledger, date(2026, 3, 10)) == Decimal("300.00")


def test_income_month_skips_savings_pair_of_same_bank(ledger: sqlite3.Connection) -> None:
    """Para konto ↔ oszczędności nie dostaje `transfer_group`, a to nadal ten sam bank."""
    income(ledger)
    ledger.execute("UPDATE account SET iban = ? WHERE id = ?", (OWN, ACC))
    ledger.execute(
        "INSERT INTO account (id, kind, currency, created_at, bank, include_in_budget) "
        "VALUES (5, 'savings', 'PLN', '2026-01-01T00:00:00', ?, 0)",
        (BANK,),
    )
    add(ledger, "-250.00", "transfer_out", day="2026-03-02", account=5, counterparty_account=OWN)
    tid = money_in(ledger, "2026-03-02", "250.00")
    assert tid in book.savings_transfer_ids(ledger)
    assert progress(ledger, date(2026, 3, 10)) == 0


def test_income_month_clipped_to_period(ledger: sqlite3.Connection) -> None:
    promo_track.start_edition(
        ledger, BANK, "x", date(2026, 3, 10), date(2026, 3, 20), "100", "income_month"
    )
    money_in(ledger, "2026-03-09", "10.00")
    money_in(ledger, "2026-03-15", "20.00")
    money_in(ledger, "2026-03-21", "40.00")
    assert progress(ledger, date(2026, 3, 25)) == Decimal("20.00")


# --- nagroda ---------------------------------------------------------------------------------


def test_reward_needs_exact_amount_since_start(ledger: sqlite3.Connection) -> None:
    reward(ledger)
    assert only(ledger, date(2026, 3, 1)).bonus == Decimal("300.00")
    money_in(ledger, "2025-12-31", "300.00")  # przed startem
    money_in(ledger, "2026-02-01", "300.01")
    money_in(ledger, "2026-02-02", "299.99")
    money_in(ledger, "2026-02-03", "300.00", account=1)  # inny bank
    money_in(ledger, "2026-02-04", "300.00", transfer_group="x")  # przelew własny
    assert not only(ledger, date(2026, 3, 1)).met
    money_in(ledger, "2026-07-15", "300.00", "other")  # po terminie też się liczy
    assert only(ledger, date(2026, 8, 1)).met


# --- formularz i propozycje ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "threshold"),
    [
        ("cashless", "1000"),
        ("cashless", "2,5"),
        ("cashless", ""),
        ("income_month", "0"),
        ("income_month", ""),
        ("reward", "-5"),
        ("manual", "5"),
    ],
)
def test_edition_validation(ledger: sqlite3.Connection, kind: str, threshold: str) -> None:
    with pytest.raises(PiggyError):
        promo_track.start_edition(ledger, BANK, "x", START, END, threshold, kind)
    assert promo_track.tracks(ledger) == []


def test_new_kinds_require_target_and_are_not_proposed_by_ai(ledger: sqlite3.Connection) -> None:
    tid = income(ledger)
    for kind in ("income_month", "reward"):
        with pytest.raises(promo_track.PromoError):
            promo_track.add_condition(ledger, tid, kind, "x")
        enum = promo_track.SCHEMA["properties"]["conditions"]["items"]["properties"]["kind"]
        assert kind not in enum["enum"]
        found = promo_track.parse_proposal(
            {"conditions": [{"kind": kind, "label": "x", "target": 5}]}
        )
        assert found.conditions == ()


def test_new_tracks_do_not_pose_as_savings_promo(ledger: sqlite3.Connection) -> None:
    income(ledger)
    reward(ledger)
    assert promo_track.active_for_bank(ledger, BANK, date(2026, 3, 1)) is None


# --- dzwonek i push: wpływ -------------------------------------------------------------------


def test_income_alert_from_25th_only_when_missing(ledger: sqlite3.Connection) -> None:
    income(ledger)
    money_in(ledger, "2026-03-02", "999.99")
    assert bell(ledger, date(2026, 3, 24)) == [] and due(ledger, date(2026, 3, 24)) == []
    (item,) = bell(ledger, date(2026, 3, 25))
    assert item.severity == "warn" and "marzec 2026" in item.title and BANK in item.title
    (msg,) = due(ledger, date(2026, 3, 25))
    assert msg.period == "2026-03"
    summary.mark_sent(ledger, msg)
    (again,) = due(ledger, date(2026, 3, 31))
    assert (again.kind, again.period) == (msg.kind, msg.period)  # raz w miesiącu
    assert due(ledger, date(2026, 4, 25))[0].period == "2026-04"
    money_in(ledger, "2026-03-26", "0.01")
    assert bell(ledger, date(2026, 3, 27)) == [] and due(ledger, date(2026, 3, 27)) == []


def test_income_silent_outside_period(ledger: sqlite3.Connection) -> None:
    promo_track.start_edition(
        ledger, BANK, "x", date(2026, 4, 1), date(2027, 6, 30), "100", "income_month"
    )
    assert bell(ledger, date(2026, 3, 28)) == [] and due(ledger, date(2026, 3, 28)) == []
    assert due(ledger, date(2027, 7, 28)) == []


def test_income_end_window_lists_manual_conditions(ledger: sqlite3.Connection) -> None:
    tid = income(ledger, end=date(2026, 6, 30))
    promo_track.add_condition(ledger, tid, "manual", "Nie wypowiadaj polisy")
    money_in(ledger, "2026-05-02")
    money_in(ledger, "2026-06-02")
    assert bell(ledger, date(2026, 5, 30)) == []  # 31 dni przed końcem
    (item,) = bell(ledger, date(2026, 6, 10))
    assert "30.06.2026" in item.title and "Nie wypowiadaj polisy" in item.detail
    (after,) = bell(ledger, date(2026, 9, 1))
    assert "30.06.2026" in after.title and "Nie wypowiadaj polisy" in after.detail
    assert "spełnione" not in after.title
    assert due(ledger, date(2026, 6, 25)) == [] and due(ledger, date(2026, 9, 1)) == []


# --- dzwonek i push: nagroda -----------------------------------------------------------------


def test_reward_before_term_like_ordinary_track(ledger: sqlite3.Connection) -> None:
    reward(ledger)
    assert bell(ledger, date(2026, 6, 1)) == []
    (item,) = bell(ledger, date(2026, 6, 25))
    assert item.kind == "promo_track" and "30.06" in item.title


def test_reward_missing_after_term_bell_and_one_push(ledger: sqlite3.Connection) -> None:
    reward(ledger)
    (item,) = bell(ledger, date(2026, 7, 1))
    assert "nagroda nie przyszła" in item.title and item.severity == "warn"
    (msg,) = due(ledger, date(2026, 7, 1))
    assert "nagroda nie przyszła" in msg.title
    (later,) = due(ledger, date(2026, 9, 1))
    assert (later.kind, later.period) == (msg.kind, msg.period)
    money_in(ledger, "2026-07-05", "300.00")
    (met,) = bell(ledger, date(2026, 7, 6))
    assert "spełnione" in met.title
    assert due(ledger, date(2026, 7, 6)) == []


# --- panel -----------------------------------------------------------------------------------


async def test_web_income_and_reward_editions(service: Service) -> None:
    service.conn.execute(
        "INSERT INTO account (id, kind, currency, created_at, bank) "
        "VALUES (60, 'current', 'PLN', '2026-01-01T00:00:00', ?)",
        (BANK,),
    )
    base = {"bank": BANK, "start": "2026-01-01", "end": "2030-12-31"}
    async with _client(service) as client:
        for data in (
            {"kind": "income_month", "threshold": "1 000,00", "title": "Wymóg"},
            {"kind": "reward", "threshold": "300", "title": "Nagroda"},
        ):
            r = await client.post("/invest/promos/edition", data={**base, **data})
            assert r.status_code == 303
        first, second = promo_track.tracks(service.conn)
        promo_track.add_condition(service.conn, first.id, "manual", "Polisa")
        page = (await client.get("/invest")).text
    assert "0,00" in page and "czeka" in page and "od 25. dnia" in page
    assert "tylko dla kont Millennium" not in page
    manual = promo_track.tracks(service.conn)[0].conditions[1]
    assert f"conditions/{manual.id}/toggle" not in page
    assert f"promos/{first.id}/paid" not in page
    assert second.bonus == Decimal("300.00")


# --- wymóg wpływu nie łączy się z licznikami ---------------------------------------------------

COUNTERS = ("payments", "income", "cashless", "reward")


@pytest.mark.parametrize("kind", COUNTERS)
def test_income_month_does_not_mix_with_counters(ledger: sqlite3.Connection, kind: str) -> None:
    tid = income(ledger)
    with pytest.raises(promo_track.PromoError, match="osobn"):
        promo_track.add_condition(ledger, tid, kind, "x", "5")
    promo_track.add_condition(ledger, tid, "manual", "Polisa")
    other = promo_track.start_edition(ledger, BANK, "y", START, END, "5")
    ledger.execute("UPDATE promo_condition SET kind = ? WHERE track_id = ?", (kind, other))
    with pytest.raises(promo_track.PromoError, match="osobn"):
        promo_track.add_condition(ledger, other, "income_month", "x", "5")


async def test_web_income_month_outside_ledger_form_and_close(service: Service) -> None:
    service.conn.execute(
        "INSERT INTO account (id, kind, currency, created_at, bank) "
        "VALUES (60, 'current', 'PLN', '2026-01-01T00:00:00', ?)",
        (BANK,),
    )
    live = income(service.conn, end=date(2099, 12, 31))
    service.conn.execute("UPDATE promo_track SET ledger = 0 WHERE id = ?", (live,))
    counter = promo_track.start_edition(service.conn, BANK, "y", START, date(2099, 1, 1), "5")
    async with _client(service) as client:
        page = (await client.get("/invest")).text
        (cond,) = next(t for t in promo_track.tracks(service.conn) if t.id == live).conditions
        assert f"conditions/{cond.id}/toggle" not in page
        form = page.split(f"promos/{live}/conditions")[1].split("</form>")[0]
        assert all(f'value="{k}"' not in form for k in COUNTERS)
        assert 'value="manual"' in form and 'value="income_month"' in form
        form = page.split(f"promos/{counter}/conditions")[1].split("</form>")[0]
        assert 'value="income_month"' not in form and 'value="reward"' in form
        assert 'value="done"' not in page  # okres trwa
        service.conn.execute("UPDATE promo_track SET end_date = '2026-01-31' WHERE id = ?", (live,))
        page = (await client.get("/invest")).text
        assert page.count('value="done"') == 1
        await client.post(f"/invest/promos/{live}/status", data={"status": "done"})
    assert {t.id: t.status for t in promo_track.tracks(service.conn)}[live] == "done"
