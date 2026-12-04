"""Faktury za media (M37): PDF prosto z `/share` (tylko odczyt)."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import FileResponse, Response

from budget import invoices
from budget.web.common import Panel


def router(panel: Panel) -> APIRouter:
    r = APIRouter()
    service, conn = panel.service, panel.conn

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
