"""E5 „Zdrowie danych”: tabela źródeł, karta w dzwonku, ekran Status, kopie, źródło czatu."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import stat
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from budget import (
    fx,
    health,
    inbox,
    invest_blogs,
    invest_sources,
    ledger,
    promo_watch,
    promo_watch_velo,
    sessions,
    sync_service,
    wibor,
)
from budget.ask import sources
from budget.eb_models import SessionResponse
from budget.ha_client import HAClient
from budget.service import Service
from budget.settings import Settings
from budget.snapshot import Snapshot
from budget.storage import db
from budget.web.app import create_app

from .conftest import BASE
from .test_categorize_engine import add, conn
from .test_loan import make as make_loan
from .test_savings import make as make_savings

__all__ = ["conn"]

WAW = ZoneInfo("Europe/Warsaw")
NOW = datetime(2026, 10, 20, 12, 0, tzinfo=WAW)
FIXTURES = Path(__file__).parent / "fixtures"
SESSION = json.loads((FIXTURES / "eb_mock_session.json").read_text(encoding="utf-8"))
PROXY = ("172.30.32.2", 50000)
INGRESS = "/api/hassio_ingress/tok123"
UID = SESSION["accounts"][2]["uid"]
BANK = "Mock ASPSP"


def keys(c: sqlite3.Connection, settings: Settings | None = None) -> list[str]:
    return [r.key for r in health.rows(c, settings or Settings(), NOW)]


def row(c: sqlite3.Connection, key: str, settings: Settings | None = None) -> health.Source:
    return next(r for r in health.rows(c, settings or Settings(), NOW) if r.key == key)


def bank_account(c: sqlite3.Connection) -> int:
    sessions.store_session(
        c, SessionResponse.from_api({**SESSION, "accounts": [SESSION["accounts"][2]]})
    )
    found = ledger.account_by_alias(c, "eb_uid", UID)
    assert found is not None
    return found


def snapshot(c: sqlite3.Connection, account_id: int, at: str) -> None:
    c.execute(
        "INSERT INTO balance_snapshot (account_id, balance_type, amount, currency, fetched_at) "
        "VALUES (?, 'ITAV', '1.00', 'PLN', ?)",
        (account_id, at),
    )


def cards(c: sqlite3.Connection, when: datetime = NOW) -> list[inbox.Item]:
    ctx = inbox.Context(when, Snapshot(c))
    return inbox.source_stale(c, ctx, inbox.BalanceMemo())


# --- health.rows ---------------------------------------------------------------------------------


def test_only_sources_read_by_the_scheduler(conn: sqlite3.Connection) -> None:
    assert keys(conn) == ["invest:obligacje", "invest:lokaty", "invest:konta", "promo_velo"]
    assert all(r.state == "never" for r in health.rows(conn, Settings(), NOW))


def test_conditional_sources_appear_with_their_conditions(conn: sqlite3.Connection) -> None:
    account = bank_account(conn)
    make_loan(conn, reference_index="POLSTR1M")
    make_savings(conn)
    conn.execute(
        "INSERT INTO account (kind, currency, created_at) VALUES ('fx', 'EUR', '2026-01-01')"
    )
    ai = Settings(ai_base_url="http://router", invest_daily_calls=1)
    assert keys(conn, ai) == [
        f"bank:{account}",
        "quotes:POLSTR1M",
        "nbp",
        "invest:obligacje",
        "invest:lokaty",
        "invest:konta",
        "blogs",
        "promo_profit",
        "promo_velo",
    ]
    assert "blogs" not in keys(conn, Settings(ai_base_url="http://router", invest_daily_calls=0))


def test_bank_stale_after_one_calendar_day_others_after_two(conn: sqlite3.Connection) -> None:
    account = bank_account(conn)
    snapshot(conn, account, "2026-10-19T00:30:00+02:00")
    assert row(conn, f"bank:{account}").state == "ok"
    conn.execute("DELETE FROM balance_snapshot")
    snapshot(conn, account, "2026-10-18T21:00:00+00:00")  # 23:00 czasu lokalnego 18.10
    assert row(conn, f"bank:{account}").state == "stale"
    db.kv_set(conn, promo_watch_velo.KEY, {"ok_at": "2026-10-18T07:00:00+02:00"})
    assert row(conn, "promo_velo").state == "ok"
    db.kv_set(conn, promo_watch_velo.KEY, {"ok_at": "2026-10-17T23:00:00+02:00"})
    assert row(conn, "promo_velo").state == "stale"


def test_bank_failure_is_an_error_without_a_second_card(conn: sqlite3.Connection) -> None:
    account = bank_account(conn)
    snapshot(conn, account, "2026-10-10T07:00:00+02:00")
    assert [c.kind for c in cards(conn)] == [f"source:bank:{account}"]
    db.kv_set(conn, sync_service.BANK_FAILURES_KEY, {BANK: 2})
    for at in ("2026-10-11T07:00:00+00:00", "2026-10-12T07:00:00+00:00"):
        conn.execute(
            "INSERT INTO sync_log (started_at, status, detail) VALUES (?, 'error', 'błąd sieci')",
            (at,),
        )
    got = row(conn, f"bank:{account}")
    assert (got.state, got.error) == ("error", "błąd sieci")
    assert got.error_since == datetime(2026, 10, 11, 9, 0, tzinfo=WAW)
    assert cards(conn) == []  # tę sprawę pokazuje już karta „Nieudane synchronizacje”


def test_bank_error_ignores_runs_of_other_banks(conn: sqlite3.Connection) -> None:
    for at, detail in (
        ("2026-10-11T07:00:00+00:00", f"{BANK}: błąd sieci"),
        ("2026-10-12T07:00:00+00:00", "Bank B: limit zapytań"),
    ):
        conn.execute(
            "INSERT INTO sync_log (started_at, status, detail) VALUES (?, 'error', ?)", (at, detail)
        )
    text, since = health._bank_error(conn, BANK, 1, prefixed=True)
    assert (text, since) == ("błąd sieci", "2026-10-11T07:00:00+00:00")


def test_state_from_before_the_update_uses_checked(conn: sqlite3.Connection) -> None:
    db.kv_set(conn, promo_watch_velo.KEY, {"checked": "2026-10-20T07:00:00+02:00"})
    assert row(conn, "promo_velo").last_ok == datetime(2026, 10, 20, 7, tzinfo=WAW)
    db.kv_set(
        conn,
        promo_watch_velo.KEY,
        {
            "checked": "2026-10-20T07:00:00+02:00",
            "error": "x",
            "error_since": "2026-10-20T07:00:00",
        },
    )
    got = row(conn, "promo_velo")
    assert got.last_ok is None and got.state == "error"


def test_old_invest_state_is_split_into_three_parts(conn: sqlite3.Connection) -> None:
    db.kv_set(
        conn,
        invest_sources.KEY,
        {"error": "lokaty: SourceError: x", "error_since": "2026-10-15T07:00:00"},
    )
    assert row(conn, "invest:lokaty").state == "error"
    assert row(conn, "invest:obligacje").state == "never"
    db.kv_set(conn, invest_sources.KEY, {"checked": "2026-10-20T07:00:00"})
    assert row(conn, "invest:konta").state == "ok"


# --- stemple udanego odczytu ---------------------------------------------------------------------


async def test_wibor_keeps_last_success_after_a_failure(conn: sqlite3.Connection) -> None:
    db.kv_set(conn, "wibor", {"checked": "2026-10-01T07:00:00"})  # sprzed aktualizacji

    async def boom(day: date | None) -> dict[date, Decimal]:
        raise wibor.WibError("układ")

    await wibor.refresh(conn, NOW, "WIBOR3M", (), boom)
    assert db.kv_get(conn, "wibor")["ok_at"] == "2026-10-01T07:00:00"

    async def good(day: date | None) -> dict[date, Decimal]:
        return {date(2026, 10, 19): Decimal("3.8")}

    await wibor.refresh(conn, NOW, "WIBOR3M", (), good)
    assert db.kv_get(conn, "wibor")["ok_at"] == NOW.isoformat()


async def test_invest_parts_have_own_state(conn: sqlite3.Connection) -> None:
    from .test_invest_sources import PAGES, feed

    await invest_sources.refresh(conn, NOW, feed(PAGES | {invest_sources.DEPOSITS_URL: "<p>"}))
    assert row(conn, "invest:obligacje").state == "ok"
    assert row(conn, "invest:lokaty").state == "error"
    assert invest_sources.checked(conn) is None
    later = NOW + timedelta(minutes=1)
    await invest_sources.refresh(conn, later, feed(PAGES), only="lokaty")
    assert row(conn, "invest:lokaty").state == "ok"
    assert row(conn, "invest:obligacje").last_ok == NOW
    assert invest_sources.error(conn) is None
    assert invest_sources.checked(conn) is None  # częściowy odczyt nie zastępuje dziennego


async def test_blogs_promo_and_velo_stamp_success(conn: sqlite3.Connection) -> None:
    feed_xml = (
        "<rss><channel><item><link>https://blog.test/a</link><title>Nic</title>"
        "<pubDate>Mon, 19 Oct 2026 10:00:00 +0200</pubDate></item></channel></rss>"
    )

    async def get(url: str) -> str:
        return feed_xml

    ai = Settings(ai_base_url="http://router")
    await invest_blogs.refresh(conn, ai, NOW, get)
    assert row(conn, "blogs", ai).last_ok == NOW

    from .test_promo_watch import text

    async def pdf() -> str:
        return text()

    make_savings(conn)
    await promo_watch.refresh(conn, NOW, pdf)
    assert row(conn, "promo_profit").last_ok == NOW

    page = (FIXTURES / "velobank_ror_oferta_2026_12.html").read_text("utf8")

    async def html() -> str:
        return page

    await promo_watch_velo.refresh(conn, NOW, html)
    assert row(conn, "promo_velo").last_ok == NOW


async def test_nbp_state(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO account (kind, currency, created_at) VALUES ('fx', 'EUR', '2026-01-01')"
    )

    async def boom(cur: str, start: date, end: date) -> dict[date, Decimal]:
        raise OSError("brak sieci")

    await fx.refresh(conn, NOW.date(), boom)
    got = row(conn, "nbp")
    assert got.state == "error" and "OSError" in got.error and got.error_since

    async def good(cur: str, start: date, end: date) -> dict[date, Decimal]:
        return {NOW.date(): Decimal("4.2")}

    await fx.refresh(conn, NOW.date(), good)
    assert not row(conn, "nbp").error and row(conn, "nbp").last_ok
    db.kv_set(conn, fx.KEY, None)
    await fx.refresh(conn, NOW.date(), boom)  # kursy świeże — nic do pobrania to też sukces
    assert not row(conn, "nbp").error and row(conn, "nbp").last_ok
    await fx.refresh(conn, NOW.date(), boom, force=True)
    assert row(conn, "nbp").error


# --- dzwonek -------------------------------------------------------------------------------------


def test_card_only_after_three_days(conn: sqlite3.Connection) -> None:
    db.kv_set(conn, promo_watch_velo.KEY, {"ok_at": "2026-10-17T12:00:00+02:00"})
    assert cards(conn) == []
    (card,) = cards(conn, NOW + timedelta(minutes=1))
    assert (card.kind, card.link, card.severity) == ("source:promo_velo", "/piggy#velo", "warn")
    db.kv_set(
        conn,
        promo_watch_velo.KEY,
        {"error": "OSError: x", "error_since": "2026-10-17T12:00:00+02:00"},
    )
    assert cards(conn) == [] and cards(conn, NOW + timedelta(minutes=1))
    db.kv_set(
        conn,
        promo_watch_velo.KEY,
        {"held": True, "error": "x", "error_since": "2026-10-01T12:00:00+02:00"},
    )
    assert cards(conn) == []  # zostaje karta velo_held


def test_balance_card_links_to_status(conn: sqlite3.Connection) -> None:
    class Memo(inbox.BalanceMemo):
        def get(self, c: sqlite3.Connection) -> list[ledger.BalanceCheck]:
            return [ledger.BalanceCheck(1, snapshot_checks=[("x", Decimal(1), Decimal(2))])]

    found = inbox.operational(conn, inbox.Context(NOW, Snapshot(conn)), Memo())
    assert [c.link for c in found if c.kind == "balance"] == ["/status#reconcile"]


# --- czat ----------------------------------------------------------------------------------------


def test_chat_source_redacts_names_and_errors(conn: sqlite3.Connection) -> None:
    account = bank_account(conn)
    conn.execute("UPDATE account SET display_name = 'Konto Alfa' WHERE id = ?", (account,))
    snapshot(conn, account, "2026-10-20T07:00:00+02:00")
    db.kv_set(conn, promo_watch_velo.KEY, {"error": "sekretny błąd", "error_since": "2026-10-20"})
    ctx = sources.Ctx(conn, Snapshot(conn), NOW.date(), NOW, NOW.date().replace(day=1))
    res = sources.run("dane", ctx)
    assert any("Konto Alfa" in f.label for f in res.facts)
    sent = json.dumps(res.for_llm(), ensure_ascii=False)
    assert "[K1]" in sent and "20.10.2026" in sent
    for private in ("Konto Alfa", BANK, "Velobank", "sekretny"):
        assert private not in sent
    assert res.link == "/status"


# --- panel ---------------------------------------------------------------------------------------


@pytest.fixture
def service(tmp_path: Path, private_pem: bytes) -> Service:
    settings = Settings(
        eb_application_id="app-kid-1",
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "data",
        share_dir=tmp_path / "share",
        eb_base_url=BASE,
    )
    settings.private_key_path.parent.mkdir(parents=True)
    settings.private_key_path.write_bytes(private_pem)
    return Service(settings, db.connect(settings.db_path), HAClient(None), tz=WAW)


def _client(service: Service, peer: tuple[str, int] = PROXY) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app(service), client=peer)
    return httpx.AsyncClient(
        transport=transport, base_url="http://addon", headers={"X-Ingress-Path": INGRESS}
    )


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(service) as c:
        yield c


async def test_status_page_sections(client: httpx.AsyncClient, service: Service) -> None:
    page = (await client.get("/status")).text
    assert page.index("Zdrowie danych") < page.index("Kopie") < page.index('id="requests"')
    assert f'action="{INGRESS}/status/source/refresh"' in page
    assert f'href="{INGRESS}/status/backup.db"' in page and "brak" in page
    assert f'href="{INGRESS}/status/transactions.csv"' in page
    for section in ("requests", "summaries", "ai", "chat-log", "year-eval", "learn", "runs"):
        assert f'<details class="card fold" id="{section}">' in page
    assert '<details class="card fold" id="reconcile" open>' in page
    opened = (await client.get("/status?open=learn")).text
    assert '<details class="card fold" id="learn" open>' in opened


async def test_status_lists_newest_backup_copy(client: httpx.AsyncClient, service: Service) -> None:
    path = service.settings.db_path
    path.with_name(f"{path.name}.pre-007").write_bytes(b"")
    page = (await client.get("/status")).text
    assert f"{date.today():%d.%m.%Y}" in page


async def test_reconcile_one_line_per_account(client: httpx.AsyncClient, service: Service) -> None:
    from .test_ledger import CARD_IBAN, _itbd, account

    with ledger.transaction(service.conn):
        card = ledger.upsert_eb_account(service.conn, account("u-card", CARD_IBAN, "Visa"))
    _itbd(service.conn, card, "0.00", "2026-10-01T07:00:00+00:00")
    _itbd(service.conn, card, "50.00", "2026-10-05T07:00:00+00:00")
    page = (await client.get("/status")).text
    assert f'<details class="check" data-account="{card}" open>' in page
    service.conn.execute("DELETE FROM balance_snapshot")
    page = (await client.get("/status")).text
    assert f'<details class="check" data-account="{card}">' in page


@pytest.mark.parametrize(
    ("path", "data", "section"),
    [
        ("/status/year-eval", {}, "year-eval"),
        ("/learn/eval", {}, "learn"),
        ("/ai/run", {}, "ai"),
        ("/summary/send", {"kind": "zły"}, "summaries"),
        ("/status/reconcile-base", {"account_id": "999"}, "reconcile"),
    ],
)
async def test_action_reopens_its_section(
    client: httpx.AsyncClient, path: str, data: dict[str, str], section: str
) -> None:
    r = await client.post(path, data=data)
    assert r.headers["location"] == f"{INGRESS}/status?open={section}#{section}"


async def test_refresh_source_reports_success_and_failure(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def page() -> str:
        return (FIXTURES / "velobank_ror_oferta_2026_12.html").read_text("utf8")

    real = promo_watch_velo.refresh

    async def good(c: sqlite3.Connection, now: datetime) -> None:
        await real(c, now, page)

    monkeypatch.setattr(promo_watch_velo, "refresh", good)
    r = await client.post("/status/source/refresh", data={"key": "promo_velo"})
    assert r.status_code == 303 and r.headers["location"] == f"{INGRESS}/status"
    assert "odświeżone" in (await client.get("/status")).text

    async def bad(c: sqlite3.Connection, now: datetime) -> None:
        async def boom() -> str:
            raise OSError("brak sieci")

        await real(c, now, boom)

    monkeypatch.setattr(promo_watch_velo, "refresh", bad)
    await client.post("/status/source/refresh", data={"key": "promo_velo"})
    assert "nie udało się" in (await client.get("/status")).text


async def test_refresh_unknown_key(client: httpx.AsyncClient) -> None:
    await client.post("/status/source/refresh", data={"key": "bank:999"})
    assert "Nieznane źródło" in (await client.get("/status")).text


async def test_parallel_refresh_reads_once(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    gate = asyncio.Event()

    async def slow(c: sqlite3.Connection, now: datetime) -> None:
        calls.append(1)
        await gate.wait()

    monkeypatch.setattr(promo_watch_velo, "refresh", slow)
    first = asyncio.create_task(service.refresh_source("promo_velo"))
    await asyncio.sleep(0)
    level, message = await service.refresh_source("promo_velo")
    assert level == "warn" and "już trwa" in message
    gate.set()
    await first
    assert calls == [1]


@respx.mock
async def test_refresh_bank_syncs_that_bank_with_psu(
    client: httpx.AsyncClient, service: Service
) -> None:
    account = bank_account(service.conn)
    respx.get(f"{BASE}/accounts/{UID}/balances").mock(
        return_value=httpx.Response(
            200,
            json={
                "balances": [
                    {
                        "name": "x",
                        "balance_amount": {"currency": "PLN", "amount": "1.00"},
                        "balance_type": "ITAV",
                    }
                ]
            },
        )
    )
    tx = respx.get(f"{BASE}/accounts/{UID}/transactions").mock(
        return_value=httpx.Response(200, json={"transactions": []})
    )
    await client.post(
        "/status/source/refresh",
        data={"key": f"bank:{account}"},
        headers={"X-Forwarded-For": "192.0.2.7"},
    )
    assert tx.calls.last.request.headers["Psu-Ip-Address"] == "192.0.2.7"
    assert "odświeżone" in (await client.get("/status")).text


# --- kopie ---------------------------------------------------------------------------------------


def _txn(service: Service, amount: str) -> None:
    account = bank_account(service.conn)
    add(service.conn, amount, account=account)


def _leftovers(service: Service) -> list[str]:
    return [p.name for p in service.settings.data_dir.glob("export-*")]


async def test_backup_download_opens_in_sqlite(
    client: httpx.AsyncClient, service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _txn(service, "-1.00")
    modes: list[int] = []
    real = Path.read_bytes

    def spy(self: Path) -> bytes:
        if self.name.startswith("export-"):
            modes.append(stat.S_IMODE(self.stat().st_mode))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", spy)
    r = await client.get("/status/backup.db")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    copy = tmp_path / "copy.db"
    copy.write_bytes(r.content)
    with sqlite3.connect(copy) as c:
        assert c.execute("SELECT count(*) FROM txn").fetchone()[0] == 1
    assert modes == [0o600] and _leftovers(service) == []


async def test_backup_file_is_removed_after_an_error(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Path) -> bytes:
        raise OSError("dysk")

    monkeypatch.setattr(Path, "read_bytes", broken)
    with pytest.raises(OSError):
        await client.get("/status/backup.db")
    assert _leftovers(service) == []


async def test_transactions_csv_escapes_formulas(
    client: httpx.AsyncClient, service: Service
) -> None:
    _txn(service, "-12.50")
    service.conn.execute(
        "UPDATE txn SET counterparty_name = '=cmd', merchant = NULL, description = '@opis; z'"
    )
    r = await client.get("/status/transactions.csv")
    assert r.content.startswith(b"\xef\xbb\xbf")
    lines = r.content.decode("utf-8-sig").splitlines()
    assert lines[0] == "data;konto;kwota;waluta;kontrahent;opis;kategoria"
    cells = lines[1].split(";", 4)
    assert cells[2] == "-12.50" and cells[4].startswith("'=cmd;\"'@opis; z\"")


@pytest.mark.parametrize("path", ["/status/backup.db", "/status/transactions.csv"])
async def test_downloads_only_through_ingress(service: Service, path: str) -> None:
    async with _client(service, peer=("192.0.2.1", 1)) as c:
        assert (await c.get(path)).status_code == 403
