"""M41 E5b: „kroki z terminem” — śledzenie bez licznika, tylko warunki ręczne i data."""

from __future__ import annotations

import sqlite3
from datetime import date

import pytest

from budget import promo_track
from budget.piggy import PiggyError
from budget.service import Service

from .test_categorize_engine import conn
from .test_promo_cashless import BANK, ledger
from .test_promo_income import bell, due
from .test_web import _client, service

__all__ = ["conn", "ledger", "service"]

START, END = date(2026, 1, 1), date(2026, 6, 30)


def steps(c: sqlite3.Connection, text: str = "Złóż wniosek\n\n  Podpisz   aneks \n") -> int:
    return promo_track.start_edition(c, BANK, "Aneks", START, END, "", "steps", text)


def only(c: sqlite3.Connection) -> promo_track.Track:
    (t,) = promo_track.tracks(c, today=date(2026, 3, 1))
    return t


def tick(c: sqlite3.Connection, index: int) -> None:
    promo_track.toggle_condition(c, only(c).conditions[index].id)


def test_steps_edition_makes_manual_conditions(ledger: sqlite3.Connection) -> None:
    steps(ledger)
    t = only(ledger)
    assert t.steps and t.bonus is None
    assert [(c.kind, c.label, c.progress) for c in t.conditions] == [
        ("step", "Złóż wniosek", None),
        ("step", "Podpisz aneks", None),
    ]
    assert ledger.execute("SELECT ledger FROM promo_track").fetchone()[0] == 0
    assert promo_track.active_for_bank(ledger, BANK, date(2026, 3, 1)) is None
    assert "step" not in promo_track.AI_KINDS


@pytest.mark.parametrize("text", ["", " \n  \n"])
def test_steps_need_at_least_one_line(ledger: sqlite3.Connection, text: str) -> None:
    with pytest.raises(PiggyError):
        steps(ledger, text)
    assert promo_track.tracks(ledger) == []


def test_other_tracks_are_not_steps(ledger: sqlite3.Connection) -> None:
    tid = promo_track.start_edition(ledger, BANK, "x", START, END, "5")
    assert not only(ledger).steps
    promo_track.add_condition(ledger, tid, "manual", "Zgoda")
    assert not only(ledger).steps
    with pytest.raises(promo_track.PromoError):
        promo_track.set_status(ledger, tid, "done")


def test_bell_from_the_start_warns_in_the_last_two_weeks(ledger: sqlite3.Connection) -> None:
    steps(ledger)
    (early,) = bell(ledger, date(2026, 1, 2))
    assert early.severity == "info" and "30.06.2026" in early.title
    assert "Złóż wniosek; Podpisz aneks" in early.detail
    (before,) = bell(ledger, date(2026, 6, 15))
    assert before.severity == "info"
    (soon,) = bell(ledger, date(2026, 6, 16))
    assert soon.severity == "warn" and soon.title != early.title  # ukryta wcześniej wraca
    (late,) = bell(ledger, date(2026, 8, 1))
    assert late.severity == "warn" and "minął" in late.title
    tick(ledger, 0)
    (item,) = bell(ledger, date(2026, 8, 1))
    assert "Złóż" not in item.detail and "Podpisz aneks" in item.detail


def test_push_14_7_2_days_before_with_open_steps(ledger: sqlite3.Connection) -> None:
    tid = steps(ledger)
    sent = [d for d in range(1, 31) if due(ledger, date(2026, 6, d))]
    assert sent == [16, 23, 28]
    tick(ledger, 0)
    (msg,) = due(ledger, date(2026, 6, 23))
    assert (msg.kind, msg.period) == (f"promo_track_{tid}", "2026-06-30-7")
    assert "Podpisz aneks" in msg.text and "Złóż" not in msg.text
    assert due(ledger, date(2026, 7, 1)) == []


def test_all_done_leaves_one_close_card_and_no_push(ledger: sqlite3.Connection) -> None:
    tid = steps(ledger)
    tick(ledger, 0)
    tick(ledger, 1)
    for day in (date(2026, 2, 1), date(2026, 6, 28), date(2026, 8, 1)):
        (item,) = bell(ledger, day)
        assert item.severity == "info" and "zamknij" in item.title
        assert "premi" not in item.detail.lower()
        assert due(ledger, day) == []
    promo_track.set_status(ledger, tid, "done")
    assert only(ledger).status == "done"
    assert bell(ledger, date(2026, 6, 28)) == []


async def test_web_steps_edition(service: Service) -> None:
    service.conn.execute(
        "INSERT INTO account (id, kind, currency, created_at, bank) "
        "VALUES (60, 'current', 'PLN', '2026-01-01T00:00:00', ?)",
        (BANK,),
    )
    data = {"bank": BANK, "start": "2026-01-01", "end": "2030-12-31", "kind": "steps"}
    async with _client(service) as client:
        empty = (await client.get("/invest")).text
        assert "Kroki z terminem (bez licznika)" in empty and 'name="steps"' in empty
        field = empty.split('name="threshold"')[1].split(">")[0]
        assert "required" not in field
        r = await client.post(
            "/invest/promos/edition", data={**data, "threshold": "", "steps": "A\r\nB"}
        )
        assert r.status_code == 303
        (t,) = promo_track.tracks(service.conn)
        assert [c.label for c in t.conditions] == ["A", "B"]
        page = (await client.get("/invest")).text
        assert f"promos/{t.id}/paid" not in page and f"promos/{t.id}/bonus" not in page
        assert 'value="done"' in page and 'value="cancelled"' in page
        assert 'value="failed"' not in page
        assert f"conditions/{t.conditions[0].id}/toggle" in page
        form = page.split(f"promos/{t.id}/conditions")[1].split("</form>")[0]
        assert 'value="step"' in form and 'value="manual"' not in form
        for c in t.conditions:
            await client.post(f"/invest/promos/conditions/{c.id}/toggle")
        page = (await client.get("/invest")).text
        assert f"promos/{t.id}/paid" not in page
        await client.post(f"/invest/promos/{t.id}/status", data={"status": "done"})
        page = (await client.get("/invest")).text
    assert "zamknięta" in page


async def test_web_other_tracks_have_no_step_kind(service: Service) -> None:
    service.conn.execute(
        "INSERT INTO account (id, kind, currency, created_at, bank) "
        "VALUES (60, 'current', 'PLN', '2026-01-01T00:00:00', ?)",
        (BANK,),
    )
    tid = promo_track.start_edition(service.conn, BANK, "x", START, date(2030, 1, 1), "5")
    async with _client(service) as client:
        page = (await client.get("/invest")).text
    form = page.split(f"promos/{tid}/conditions")[1].split("</form>")[0]
    assert 'value="manual"' in form and 'value="step"' not in form
    assert 'value="done"' not in page
