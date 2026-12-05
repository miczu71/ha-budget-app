"""Faktury za media (M37): ekran z listą i płatnościami, PDF prosto z `/share` (tylko odczyt)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from budget import invoice_link, invoices, ledger, refunds, warranty
from budget.normalize import fold, matches_all, search_words
from budget.refunds import RefundError
from budget.warranty import WarrantyError
from budget.web.common import Panel


def _months(value: str) -> int:
    try:
        return int(value.strip())
    except ValueError:
        raise WarrantyError("Okres gwarancji musi być liczbą miesięcy.") from None


STATUS_LABELS = {
    "oplacona": "opłacona",
    "nieoplacona": "nieopłacona",
    "czesciowo": "częściowo opłacona",
    "w_toku": "w toku",
}


def router(panel: Panel) -> APIRouter:
    r = APIRouter()
    service, conn = panel.service, panel.conn

    @r.get("/faktury", response_class=HTMLResponse)
    async def invoice_list(
        request: Request,
        source: str | None = None,
        status: str | None = None,
        q: str | None = None,
    ) -> HTMLResponse:
        sources = {
            str(s): invoice_link.label(str(s))
            for (s,) in conn.execute("SELECT DISTINCT source FROM invoice ORDER BY source")
        }
        source = source if source in sources else ""
        status = status if status in STATUS_LABELS else ""
        q = (q or "").strip()
        words = search_words(q)
        items: dict[int, list[dict[str, Any]]] = {}
        for invoice_id, name, amount in conn.execute(
            "SELECT invoice_id, name, amount FROM invoice_item ORDER BY invoice_id, position"
        ):
            items.setdefault(invoice_id, []).append({"name": name, "amount": Decimal(amount)})
        linked = invoice_link.links(conn)
        payments: dict[int, dict[str, Any]] = {}
        for txn_id, day, amount in conn.execute(
            "SELECT t.id, coalesce(t.tx_date, t.booking_date), t.amount "
            "FROM txn t JOIN txn_invoice l ON l.txn_id = t.id"
        ):
            hit = linked[txn_id]
            payments[hit.invoice_id] = {"day": day, "paid": -Decimal(amount), "diff": hit.diff}
        today = service.now().date()
        overdue = {b.invoice_id for b in invoice_link.unpaid(conn) if b.due_on and b.due_on < today}
        filtered = [
            {
                **dict(i),
                "vendor": sources[i["source"]],
                "overdue": i["id"] in overdue,
                "payment": payments.get(i["id"]),
                "items": items.get(i["id"], []),
            }
            for i in conn.execute(
                "SELECT * FROM invoice WHERE (? = '' OR source = ?) AND (? = '' OR status = ?) "
                "ORDER BY issued_on DESC, id DESC",
                (source, source, status, status),
            )
        ]
        rows = []
        for row in filtered:
            text = " ".join(
                [
                    row["seller"] or "",
                    row["vendor"],
                    row["number"],
                    *(it["name"] for it in row["items"]),
                ]
            )
            if matches_all(fold(text), words):
                row["items_open"] = bool(words) and any(
                    w in fold(it["name"]) for it in row["items"] for w in words
                )
                rows.append(row)
        return panel.render(
            request,
            "invoices.html",
            tab="invoices",
            rows=rows,
            total=len(filtered),
            sources=sources,
            statuses=STATUS_LABELS,
            f={"source": source, "status": status, "q": q},
        )

    @r.get("/faktury/gwarancje", response_class=HTMLResponse)
    async def warranty_list(request: Request) -> HTMLResponse:
        return panel.render(
            request,
            "warranties.html",
            tab="warranties",
            rows=warranty.listing(conn),
            threshold=warranty.THRESHOLD,
        )

    @r.post("/faktury/gwarancje/{warranty_id:int}/accept")
    async def warranty_accept(
        request: Request, warranty_id: int, months: str = Form("24")
    ) -> Response:
        try:
            with ledger.transaction(conn):
                warranty.accept(conn, warranty_id, _months(months))
        except WarrantyError as exc:
            return panel.redirect(request, "/faktury/gwarancje", str(exc), "error")
        panel.service.refresh_soon()
        return panel.redirect(request, "/faktury/gwarancje", "Zapisano gwarancję.")

    @r.post("/faktury/gwarancje/{warranty_id:int}/reject")
    async def warranty_reject(request: Request, warranty_id: int) -> Response:
        try:
            with ledger.transaction(conn):
                warranty.reject(conn, warranty_id)
        except WarrantyError as exc:
            return panel.redirect(request, "/faktury/gwarancje", str(exc), "error")
        panel.service.refresh_soon()
        return panel.redirect(request, "/faktury/gwarancje", "Usunięto gwarancję.")

    @r.get("/faktury/zwroty", response_class=HTMLResponse)
    async def refund_list(request: Request) -> HTMLResponse:
        rows = refunds.listing(conn)
        inflow_days: dict[int, str] = {}  # dzień wpływu dopasowanego zwrotu (link do transakcji)
        for r in rows:
            if r.matched_txn_id is not None:
                found = conn.execute(
                    "SELECT coalesce(tx_date, booking_date) FROM txn WHERE id = ?",
                    (r.matched_txn_id,),
                ).fetchone()
                if found is not None:
                    inflow_days[r.matched_txn_id] = str(found[0])[:10]
        pdfs = {
            int(i)
            for (i,) in conn.execute(
                "SELECT id FROM invoice WHERE coalesce(pdf, '') != '' "
                "AND id IN (SELECT invoice_id FROM refund_expect)"
            )
        }
        return panel.render(
            request,
            "refunds.html",
            tab="refunds",
            rows=rows,
            inflow_days=inflow_days,
            pdfs=pdfs,
            today=service.now().date(),
        )

    @r.post("/faktury/zwroty/{refund_id:int}/close")
    async def refund_close(request: Request, refund_id: int) -> Response:
        try:
            with ledger.transaction(conn):
                refunds.close(conn, refund_id)
        except RefundError as exc:
            return panel.redirect(request, "/faktury/zwroty", str(exc), "error")
        panel.service.refresh_soon()
        return panel.redirect(request, "/faktury/zwroty", "Zamknięto oczekiwanie zwrotu.")

    @r.get("/faktury/{invoice_id:int}/pdf")
    async def invoice_pdf(invoice_id: int) -> Response:
        path = invoices.pdf_path(conn, service.settings.invoices_dir, invoice_id)
        if path is None:
            return Response("Brak pliku faktury.", 404)
        return FileResponse(
            path,
            media_type="application/pdf",
            filename=path.name,
            content_disposition_type="inline",
        )

    return r
