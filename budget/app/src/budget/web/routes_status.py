"""Ekran Status: zgoda, synchronizacja, salda, liczniki zapytań, kontrola sald."""

from __future__ import annotations

import csv
import io
import logging
import os
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from budget import (
    health,
    invest,
    invest_blogs,
    ledger,
    report,
    sessions,
    summary,
    sync_service,
    year,
)
from budget.ask import engine as ask
from budget.categorize import engine, learn
from budget.eb_client import PsuHeaders
from budget.service import ServiceError
from budget.storage import db
from budget.suggest import engine as suggest
from budget.suggest.client import AIError
from budget.timing import timed
from budget.web.common import Panel

log = logging.getLogger(__name__)


def psu_from_request(request: Request) -> PsuHeaders:
    """Dane obecnego użytkownika do nagłówków PSU (SPEC §2.3)."""
    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() or (request.client.host if request.client else None)
    h = request.headers
    return PsuHeaders(
        ip_address=ip or None,
        user_agent=h.get("user-agent"),
        accept=h.get("accept"),
        accept_language=h.get("accept-language"),
        accept_encoding=h.get("accept-encoding"),
    )


CSV_HEADER = ("data", "konto", "kwota", "waluta", "kontrahent", "opis", "kategoria")
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")  # arkusz uznałby taką komórkę za formułę


def _cell(text: object) -> str:
    value = str(text or "")
    return f"'{value}" if value.startswith(FORMULA_STARTS) else value


def transactions_csv(conn: sqlite3.Connection) -> str:
    """Wszystkie transakcje; kwoty bez zmian, teksty zabezpieczone przed formułami."""
    split: dict[int, list[str]] = {}
    for row in conn.execute(
        "SELECT s.txn_id, c.name FROM txn_split s JOIN category c ON c.id = s.category_id "
        "ORDER BY s.txn_id, s.line"
    ):
        split.setdefault(row["txn_id"], []).append(row["name"])
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(CSV_HEADER)
    for t in conn.execute(
        "SELECT t.id, coalesce(t.tx_date, t.booking_date, t.value_date) AS day, "
        "coalesce(a.display_name, a.product, 'Konto #' || a.id) AS account, t.amount, "
        "t.currency, coalesce(t.merchant, t.counterparty_name) AS party, t.description, "
        "c.name AS category FROM txn t JOIN account a ON a.id = t.account_id "
        "LEFT JOIN category c ON c.id = t.category_id ORDER BY day, t.id"
    ):
        category = ", ".join(split.get(t["id"], [])) or t["category"]
        writer.writerow(
            (
                t["day"],
                _cell(t["account"]),
                t["amount"],
                t["currency"],
                _cell(t["party"]),
                _cell(t["description"]),
                _cell(category),
            )
        )
    return out.getvalue()


def database_copy(conn: sqlite3.Connection, folder: Path) -> bytes:
    """Spójna kopia bazy przez plik tymczasowy (0600) obok niej; plik znika także po błędzie."""
    folder.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix="export-", suffix=".db", dir=folder)
    os.close(handle)
    path = Path(name)
    try:
        target = sqlite3.connect(path)
        try:
            conn.backup(target)
            target.execute("PRAGMA journal_mode=DELETE")  # jeden plik, bez -wal
        finally:
            target.close()
        return path.read_bytes()
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)


def step[T](name: str, fn: Callable[[], T]) -> T:
    with timed(name):
        return fn()


def router(panel: Panel) -> APIRouter:
    r = APIRouter()
    service, conn = panel.service, panel.conn

    def status_context() -> dict[str, Any]:
        today = service.now().date()
        record = sessions.current(conn)
        chat_log = ask.log_rows(conn)
        names = {r["id"]: r for r in conn.execute("SELECT * FROM account")}
        requests = [
            {**dict(r), "account": names.get(r["account_id"])}
            for r in sync_service.requests_today(conn, today)
        ]
        balances = conn.execute(
            "SELECT a.id, a.display_name, a.product, a.kind, a.currency, b.balance_type, "
            "b.amount, b.fetched_at FROM account a JOIN balance_snapshot b ON b.account_id = a.id "
            "WHERE b.fetched_at = (SELECT max(fetched_at) FROM balance_snapshot "
            "WHERE account_id = a.id) ORDER BY a.id, b.balance_type"
        ).fetchall()
        return {
            "record": record,
            "days_left": record.days_left() if record else None,
            "log": sync_service.recent(conn),
            "requests": requests,
            "limit": sync_service.DAILY_LIMIT,
            "balances": balances,
            "sources": step("s_sources", service.source_rows),
            "state_labels": health.STATE_LABELS,
            "backup_at": backup_at(),
            "names": {i: r["display_name"] or r["product"] or "" for i, r in names.items()},
            "checks": step(
                "s_checks",
                lambda: [(report.balance_line(c), c) for c in service.balance_memo.get(conn)],
            ),
            "missing": service.missing_config(),
            "manual_needed": service.manual_sync_needed(),
            "busy": service.lock.locked(),
            "ai": step("s_ai", ai_context),
            "summaries": step("s_summaries", summaries_context),
            "learn": db.kv_get(conn, learn.EVAL_KEY),
            "learned_stats": step("s_learned", lambda: engine.learned_stats(conn)),
            "year_eval": db.kv_get(conn, year.BACKTEST_KEY),
            "chat_log": chat_log,
            "chat_counts": Counter(e["outcome"] for e in chat_log),
        }

    def backup_at() -> str | None:
        """Data najnowszej kopii sprzed migracji (`<baza>.pre-NNN`)."""
        path = service.settings.db_path
        copies = path.parent.glob(f"{path.name}.pre-[0-9][0-9][0-9]")
        newest = max((p.stat().st_mtime for p in copies), default=None)
        if newest is None:
            return None
        return f"{datetime.fromtimestamp(newest, service.tz):%d.%m.%Y %H:%M}"

    def download(content: bytes, media: str, name: str) -> Response:
        return Response(
            content,
            media_type=media,
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    def back(request: Request, section: str, message: str, level: str = "ok") -> Response:
        """Powrót po akcji z sekcji: sekcja zostaje rozwinięta."""
        return panel.redirect(request, f"/status?open={section}#{section}", message, level)

    def summaries_context() -> dict[str, Any]:
        today = service.now().date()
        try:
            previews = []
            for kind in (summary.WEEKLY, summary.MONTHLY):
                with timed(f"s_{kind}"):
                    previews.append(service.preview_memo.get(service.snapshot, kind, today))
        except Exception:  # podgląd nie może zablokować ekranu Status
            log.exception("Podgląd podsumowań")
            previews = []
        return {
            "target": service.settings.summary_notify_service,
            "previews": previews,
            "sent": db.kv_get(conn, summary.SENT_KEY) or {},
        }

    def ai_context() -> dict[str, Any]:
        s = service.settings
        return {
            "enabled": s.ai_enabled,
            "model": s.ai_model,
            "limit": s.ai_daily_calls,
            "usage": suggest.usage(conn, service.now().date()),
            "stats": suggest.stats(conn) if s.ai_enabled else {},
            "eval": db.kv_get(conn, suggest.EVAL_KEY),
            "busy": service.ai_lock.locked(),
            "blog": blog_context() if s.ai_enabled else {},
        }

    def blog_context() -> dict[str, Any]:
        s = service.settings
        clean, total = invest.blog_accuracy(conn)
        return {
            "limit": s.invest_daily_calls,
            "calls": suggest.usage(conn, service.now().date(), invest_blogs.USAGE_KEY).get(
                "calls", 0
            ),
            "clean": clean,
            "total": total,
            "error": invest_blogs.error(conn),
        }

    @r.get("/status", response_class=HTMLResponse)
    async def status(request: Request) -> HTMLResponse:
        opened = request.query_params.get("open", "")
        return panel.render(request, "status.html", opened=opened, **status_context())

    @r.post("/status/source/refresh")
    async def source_refresh(request: Request, key: str = Form(...)) -> Response:
        level, message = await service.refresh_source(key, psu_from_request(request))
        return panel.redirect(request, "/status", message, level)

    @r.get("/status/backup.db")
    async def backup_db(request: Request) -> Response:
        content = database_copy(conn, service.settings.data_dir)
        name = f"budzet-{service.now():%Y-%m-%d}.db"
        return download(content, "application/vnd.sqlite3", name)

    @r.get("/status/transactions.csv")
    async def export_csv(request: Request) -> Response:
        content = transactions_csv(conn).encode("utf-8-sig")
        name = f"transakcje-{service.now():%Y-%m-%d}.csv"
        return download(content, "text/csv; charset=utf-8", name)

    @r.post("/sync")
    async def sync_now(request: Request) -> Response:
        if service.lock.locked():
            return panel.redirect(request, "/status", "Synchronizacja już trwa.", "warn")
        try:
            result = await service.sync("panel", psu=psu_from_request(request))
        except ServiceError as exc:
            return panel.redirect(request, "/status", str(exc), "error")
        level = "ok" if result.ok else "warn" if result.status == "partial" else "error"
        text = f"Synchronizacja: {result.status}, nowych {result.new}, zapytań {result.requests}"
        if result.detail:
            text += f" — {result.detail}"
        return panel.redirect(request, "/status", text, level)

    @r.post("/summary/send")
    async def summary_send(request: Request, kind: str = Form(...)) -> Response:
        if kind not in (summary.WEEKLY, summary.MONTHLY):
            return back(request, "summaries", "Nieznane podsumowanie.", "error")
        try:
            await service.send_summary(summary.build(service.snapshot, kind, service.now().date()))
        except ServiceError as exc:
            return back(request, "summaries", str(exc), "error")
        return back(request, "summaries", "Podsumowanie wysłane.")

    @r.post("/status/reconcile-base")
    async def reconcile_base(request: Request, account_id: int = Form(...)) -> Response:
        at = ledger.set_reconcile_base(conn, account_id)
        if at is None:
            return back(request, "reconcile", "Brak migawki salda dla tego konta.", "error")
        return back(request, "reconcile", f"Konto #{account_id}: baza kontroli salda od {at[:16]}.")

    @r.post("/ai/run")
    async def ai_run(request: Request) -> Response:
        if not service.settings.ai_enabled:
            return back(request, "ai", "Podpowiedzi AI są wyłączone.", "warn")
        if service.ai_lock.locked():
            return back(request, "ai", "Podpowiedzi AI już się liczą.", "warn")
        res = await service.suggest()
        text = f"Podpowiedzi AI: wywołań {res.calls}, zapisanych {res.stored}, czeka {res.waiting}"
        if res.error:
            return back(request, "ai", f"{text} — {res.error}", "error")
        return back(request, "ai", text, "ok" if res.calls else "warn")

    @r.post("/status/year-eval")
    async def year_eval(request: Request) -> Response:
        now = service.now()
        out = year.evaluate(service.snapshot, now.date(), now.isoformat())
        error = out["error_pct"]
        text = (
            "Pomiar prognozy rocznej: brak pełnych miesięcy do porównania"
            if error is None
            else f"Pomiar prognozy rocznej: odchylenie {error:+.1f}%".replace(".", ",")
        )
        return back(request, "year-eval", text, "ok")

    @r.post("/learn/eval")
    async def learn_eval(request: Request) -> Response:
        out = await learn.evaluate(conn)
        return back(
            request, "learn", f"Pomiar kategoryzacji: {out['months']} miesięcy historii", "ok"
        )

    @r.post("/ai/eval")
    async def ai_eval(request: Request) -> Response:
        if service.ai_lock.locked():
            return back(request, "ai", "Podpowiedzi AI już się liczą.", "warn")
        try:
            async with service.ai_lock:
                out = await suggest.evaluate(conn, service.settings, service.now().date())
        except AIError as exc:
            return back(request, "ai", f"Pomiar trafności: {exc}", "error")
        return back(request, "ai", f"Pomiar trafności: {out['n']} sprzedawców", "ok")

    return r
