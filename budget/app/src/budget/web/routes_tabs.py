"""Zakładki u góry (M28): edytor kolejności i ukrywania."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from budget import nav_layout
from budget.web.common import Panel

LAY = {
    "url": "/tabs",
    "title": "Zakładki",
    "intro": (
        "Domek i Transakcje są stałe. Resztę przestawiaj i ukrywaj w swojej grupie; "
        "grupa bez widocznych stron znika z paska."
    ),
    "done": "/",
    "grouped": True,
}


def router(panel: Panel) -> APIRouter:
    r = APIRouter()

    def editor(request: Request) -> dict[str, Any]:
        items = nav_layout.layout.load(panel.conn)
        plain, grouped = nav_layout.groups(items)
        return {"layout": items, "nav_pinned": plain, "nav_groups": grouped, "lay": LAY}

    def edited(request: Request) -> Response:
        if request.headers.get("hx-request"):
            return panel.partial(request, "_home_layout.html", **editor(request))
        return panel.redirect(request, "/tabs")

    @r.get("/tabs", response_class=HTMLResponse)
    async def tabs_page(request: Request) -> HTMLResponse:
        return panel.render(request, "tabs.html", **editor(request))

    @r.post("/tabs/move")
    async def tabs_move(request: Request, key: str = Form(...), delta: int = Form(...)) -> Response:
        if key not in nav_layout.TABS or delta not in (-1, 1):
            raise HTTPException(400)
        nav_layout.layout.move(panel.conn, key, delta)
        return edited(request)

    @r.post("/tabs/toggle")
    async def tabs_toggle(request: Request, key: str = Form(...)) -> Response:
        if key not in nav_layout.TABS:
            raise HTTPException(400)
        nav_layout.layout.toggle(panel.conn, key)
        return edited(request)

    @r.post("/tabs/reset")
    async def tabs_reset(request: Request) -> Response:
        nav_layout.layout.reset(panel.conn)
        return edited(request)

    return r
