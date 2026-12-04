"""Faktury za media (M37): ekran z listą i płatnościami, PDF prosto z `/share` (tylko odczyt)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from budget import invoice_link, invoices
from budget.normalize import fold, matches_all, search_words
from budget.web.common import Panel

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
            rows=rows,
            total=len(filtered),
            sources=sources,
            statuses=STATUS_LABELS,
            f={"source": source, "status": status, "q": q},
        )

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
