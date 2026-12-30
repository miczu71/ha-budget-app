"""E5 „Zdrowie danych”: stan każdego źródła, które harmonogram faktycznie czyta.

Jedna lista dla ekranu Status, dzwonka i czatu. Nic tu nie jest zapisywane — stan pochodzi z kv
poszczególnych monitorów, a dla banku z migawek sald i `sync_log`.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from budget import (
    fx,
    invest,
    invest_blogs,
    invest_sources,
    ledger,
    loan,
    loan_compare,
    promo_watch,
    promo_watch_velo,
    savings,
    sessions,
    sync_service,
    wibor,
)
from budget.settings import Settings
from budget.storage import db

BANK_STALE_DAYS = 1  # dni kalendarzowe od ostatniego udanego odczytu
STALE_DAYS = 2  # to samo dla pozostałych źródeł
STATE_LABELS = {"ok": "aktualne", "stale": "nieaktualne", "error": "błąd", "never": "brak odczytu"}
_PROFIT_HINT = "Sprawdź datę badania sald na stronie banku."
_INVEST = {
    "obligacje": "Obligacje skarbowe",
    "lokaty": "Ranking lokat",
    "konta": "Ranking kont oszczędnościowych",
}


@dataclass(frozen=True)
class Source:
    key: str
    label: str
    last_ok: datetime | None
    state: str  # ok | stale | error | never
    error: str
    error_since: datetime | None
    link: str
    title: str  # tytuł karty w dzwonku
    hint: str  # co znaczy brak danych (końcówka opisu karty)
    bank: str  # aspsp — tylko wiersze banku


def _moment(value: object, now: datetime) -> datetime | None:
    """Czas ze stanu w strefie `now` (stare zapisy bywają bez strefy — to czas lokalny)."""
    if not value:
        return None
    found = datetime.fromisoformat(str(value))
    if now.tzinfo is None:
        return found.replace(tzinfo=None)
    return (
        found.replace(tzinfo=now.tzinfo) if found.tzinfo is None else found.astimezone(now.tzinfo)
    )


def _source(
    now: datetime,
    key: str,
    label: str,
    raw: dict[str, object],
    *,
    link: str,
    title: str,
    hint: str = "",
    bank: str = "",
    days: int = STALE_DAYS,
) -> Source:
    error = str(raw.get("error") or "")
    # stan sprzed aktualizacji nie ma `ok_at`: `checked` bez błędu znaczy udany odczyt
    last_ok = _moment(raw.get("ok_at") or (None if error else raw.get("checked")), now)
    if error:
        state = "error"
    elif last_ok is None:
        state = "never"
    else:
        state = "stale" if (now.date() - last_ok.date()).days > days else "ok"
    since = _moment(raw.get("error_since"), now) if error else None
    return Source(
        key=key,
        label=label,
        last_ok=last_ok,
        state=state,
        error=error,
        error_since=since,
        link=link,
        title=title,
        hint=hint,
        bank=bank,
    )


def _bank_error(
    conn: sqlite3.Connection, aspsp: str, failures: int, *, prefixed: bool
) -> tuple[str, object]:
    """Tekst ostatniej nieudanej próby tego banku i początek serii. Przy kilku bankach (`prefixed`)
    liczą się tylko przebiegi z jego nazwą w opisie."""
    mine: list[tuple[str, object]] = []
    for r in conn.execute(
        "SELECT detail, started_at FROM sync_log "
        "WHERE status IN ('error', 'rate_limited', 'expired') ORDER BY id DESC"
    ):
        detail = str(r["detail"] or "")
        parts = [
            p.removeprefix(f"{aspsp}: ") for p in detail.split("; ") if p.startswith(f"{aspsp}: ")
        ]
        if parts or not prefixed:
            mine.append(("; ".join(parts) or detail, r["started_at"]))
        if len(mine) >= failures:
            break
    if not mine:
        return "synchronizacja nieudana", None
    return mine[0][0] or "synchronizacja nieudana", mine[-1][1]


def _banks(conn: sqlite3.Connection, now: datetime) -> list[Source]:
    failures = sync_service.bank_failures(conn)
    out = []
    records = sessions.current_all(conn)
    errors: dict[str, tuple[str, object]] = {}  # dziennik czytany raz na bank, nie na konto
    for record in records:
        for account in record.accounts:
            account_id = ledger.account_by_alias(conn, "eb_uid", account.uid or "")
            if account_id is None:
                continue
            meta = conn.execute(
                "SELECT display_name, product FROM account WHERE id = ?", (account_id,)
            ).fetchone()
            name = meta["display_name"] or meta["product"] or f"Konto #{account_id}"
            snapshot = next(iter(ledger.latest_balances(conn, account_id).values()), None)
            raw: dict[str, object] = {"ok_at": snapshot["fetched_at"] if snapshot else None}
            if not record.active:
                raw["error"] = "zgoda bankowa nieaktywna"
            elif count := failures.get(record.aspsp):
                if record.aspsp not in errors:
                    errors[record.aspsp] = _bank_error(
                        conn, record.aspsp, count, prefixed=len(records) > 1
                    )
                raw["error"], raw["error_since"] = errors[record.aspsp]
            out.append(
                _source(
                    now,
                    f"bank:{account_id}",
                    f"{name} ({record.aspsp})",
                    raw,
                    link="/status",
                    title=f"Nie mogę odczytać konta {name}",
                    bank=record.aspsp,
                    days=BANK_STALE_DAYS,
                )
            )
    return out


def quote_indexes(conn: sqlite3.Connection, now: datetime) -> list[str]:
    """Wskaźniki, które czyta harmonogram: kredytów i porównania ofert."""
    loans = loan.all_loans(conn)
    used = {item.reference_index for item in loans}
    return sorted(used | loan_compare.fixing_days(conn, loans, now.date()).keys())


def rows(conn: sqlite3.Connection, settings: Settings, now: datetime) -> list[Source]:
    out = _banks(conn, now)
    for index in quote_indexes(conn, now):
        name = loan.INDEXES[index]
        out.append(
            _source(
                now,
                f"quotes:{index}",
                f"Notowania {name}",
                db.kv_get(conn, wibor.SOURCES[index].key) or {},
                link="/loan",
                title=f"Nie mogę odczytać {name}",
                hint="Ekran Kredyt może liczyć ze starych notowań.",
            )
        )
    if conn.execute("SELECT 1 FROM account WHERE currency != 'PLN'").fetchone():
        out.append(
            _source(
                now,
                "nbp",
                "Kursy walut NBP",
                db.kv_get(conn, fx.KEY) or {},
                link="/status",
                title="Nie mogę pobrać kursów NBP",
                hint="Majątek w walucie obcej może być wyceniony po starym kursie.",
            )
        )
    parts = invest_sources.parts(db.kv_get(conn, invest_sources.KEY) or {})
    for part, label in _INVEST.items():
        out.append(
            _source(
                now,
                f"invest:{part}",
                label,
                parts.get(part, {}),
                link="/invest",
                title=f"Nie mogę pobrać: {label.lower()}",
                hint=f"Stawek starszych niż {invest.STALE_DAYS} dni agent nie porównuje.",
            )
        )
    if settings.ai_enabled and settings.invest_daily_calls > 0:
        out.append(
            _source(
                now,
                "blogs",
                "Blogi z promocjami (RSS)",
                db.kv_get(conn, invest_blogs.KEY) or {},
                link="/invest",
                title="Nie mogę odczytać blogów z promocjami",
                hint="Nowe oferty z blogów nie trafiają do sprawdzenia.",
            )
        )
    if savings.all_accounts(conn):
        out.append(
            _source(
                now,
                "promo_profit",
                "Regulamin Millennium Profit",
                db.kv_get(conn, promo_watch.KEY) or {},
                link="/piggy#promo",
                title="Nie mogę odczytać regulaminu promocji Profit",
                hint=_PROFIT_HINT,
            )
        )
    out.append(
        _source(
            now,
            "promo_velo",
            "Regulamin Velobanku",
            db.kv_get(conn, promo_watch_velo.KEY) or {},
            link="/piggy#velo",
            title="Nie mogę odczytać regulaminu promocji Velobanku",
        )
    )
    return out
