"""Ekran Wydatki: miesiąc albo okres od wypłaty w kategoriach (dane: `budget.spending`)."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from budget import flow, spending
from budget.spending import month_label, parse_month
from budget.web import charts
from budget.web.common import Panel
from budget.web.routes_home import payday_start, since_label


def router(panel: Panel) -> APIRouter:
    r = APIRouter()

    @r.get("/spending", response_class=HTMLResponse)
    async def spending_page(
        request: Request,
        month: str | None = None,
        flow_range: str | None = Query(None, alias="flow"),
        since_payday: str = "",
    ) -> HTMLResponse:
        today = panel.service.now().date()
        start = parse_month(month, today)
        since = None  # okres od ostatniej wypłaty, jak na karcie strony głównej
        if since_payday == "1" and start == spending.month_start(today):
            since = payday_start(panel, today)
        m = spending.build(panel.conn, start, today, since)
        year = flow_range == "year" and since is None
        if since is not None:
            first, nxt = since, today + timedelta(days=1)
        else:
            first, nxt = start, spending.add_months(start, 1)
        flow_start, flow_nxt = (
            (date(start.year, 1, 1), date(start.year + 1, 1, 1)) if year else (first, nxt)
        )
        period = (
            f"date_from={flow_start.isoformat()}"
            f"&date_to={(flow_nxt - timedelta(days=1)).isoformat()}"
        )
        ym = start.strftime("%Y-%m")
        # kolejka „do przejrzenia” filtruje tylko po miesiącu, więc poza nim jest bez filtra
        review = "/review" if year or since else f"/review?month={ym}"
        back = "since_payday=1" if since else f"month={ym}"
        label = since_label(since) if since else month_label(start)
        sankey = charts.sankey(
            flow.build(panel.conn, flow_start, flow_nxt),
            period=period,
            other_href=None if year else f"/spending?{back}",
            review_href=review,
        )
        return panel.render(
            request,
            "spending.html",
            m=m,
            label=label,
            since_on=since is not None,
            review_href=review,
            prev_label="poprzednich dniach" if since else month_label(m.prev_month),
            next_label=month_label(m.next_month) if m.next_month else "",
            sankey=sankey,
            flow_year=year,
            flow_label=str(start.year) if year else label,
            date_from=first.isoformat(),
            date_to=(nxt - timedelta(days=1)).isoformat(),
            fees=spending.fees(panel.conn, start.year, today),
        )

    return r
