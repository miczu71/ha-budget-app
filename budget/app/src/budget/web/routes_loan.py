"""Ekran „Kredyt” (M9 E1): kredyt hipoteczny wpisany ręcznie i jego harmonogram."""

from __future__ import annotations

import asyncio
import re
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Request, UploadFile
from fastapi.responses import HTMLResponse, Response

from budget import loan, loan_bank, loan_compare, loan_sim, money, rate_history, savings
from budget.ledger import transaction
from budget.loan import Scenario
from budget.recurring import series as S
from budget.web import charts
from budget.web.common import Panel

ZERO = money.ZERO
MAX_PDF = 5 * 1024 * 1024


def router(panel: Panel) -> APIRouter:
    r = APIRouter()
    conn = panel.conn

    def rates(key: str, loans: list[loan.Loan]) -> dict[str, Any]:
        """Kontekst karty z wykresem stóp (M41 E5)."""
        key = key if key in charts.RATE_RANGES else charts.RATE_DEFAULT
        series = {label: rate_history.quotes(conn, i) for i, label in loan.INDEXES.items()}
        return {
            "rate_range": key,
            "rate_ranges": charts.RATE_RANGES,
            "rate_chart": charts.rate_chart(series, panel.service.now().date(), key),
            "rate_failed": [
                label for i, label in loan.INDEXES.items() if rate_history.error(conn, i)
            ],
            "rate_loans": [(lo.name, loan.INDEXES[lo.reference_index]) for lo in loans],
        }

    @r.get("/loan", response_class=HTMLResponse)
    async def loan_page(request: Request, edit: int | None = None) -> HTMLResponse:
        loans = loan.all_loans(conn)
        today = panel.service.now().date()
        schedules = {lo.id: loan_bank.effective(conn, lo) for lo in loans}
        comparisons = {lo.id: loan_compare.compare(conn, lo, today) for lo in loans}
        return panel.render(
            request,
            "loan.html",
            today=today,
            comparisons=comparisons,
            compared={
                lo.id: loan.get(conn, lo.compare_loan_id)
                for lo in loans
                if lo.compare_loan_id is not None
            },
            compare_charts={
                lid: charts.compare_chart(c.rows) if c else None for lid, c in comparisons.items()
            },
            forecasts={lo.id: loan_sim.forecast(conn, lo, today) for lo in loans},
            pendings={lo.id: loan_sim.pending(conn, lo, today) for lo in loans},
            repriced={lo.id: next(reversed(loan.reprices(conn, lo.id)), None) for lo in loans},
            next_reprices={lo.id: loan_sim.next_reprice(lo, today) for lo in loans},
            rate_alert_pp=panel.service.settings.loan_rate_alert_pp,
            bank_staged={
                lo.id: (b, loan_bank.changes(lo, b, today))
                for lo in loans
                if (b := loan_bank.staged(conn, lo.id))
            },
            bank_saved={lo.id: loan_bank.saved(conn, lo.id) for lo in loans},
            bank_current={lo.id: loan_bank.current(conn, lo) is not None for lo in loans},
            rows=[
                (lo, loan.summary(lo, schedules[lo.id], today), schedules[lo.id]) for lo in loans
            ],
            series=[s for s in S.all_series(conn, ("active",)) if s.direction == "out"],
            account=next(iter(savings.all_accounts(conn)), None),
            edit=next((lo for lo in loans if lo.id == edit), None),
            archived=loan.archived_loans(conn),
            kinds=loan.KINDS,
            indexes=loan.INDEXES,
            reset_choices=loan.RESET_CHOICES,
            day_counts=loan.DAY_COUNTS,
            roundings=loan.ROUNDINGS,
            **rates(charts.RATE_DEFAULT, loans),
        )

    @r.get("/loan/rates", response_class=HTMLResponse)
    async def loan_rates(request: Request) -> HTMLResponse:
        """Wykres stóp dla wybranego zakresu (htmx)."""
        key = request.query_params.get("range", "")
        return panel.partial(request, "_rate_chart.html", **rates(key, loan.all_loans(conn)))

    async def save(request: Request, loan_id: int | None) -> Response:
        field = {k: str(v) for k, v in (await request.form()).items()}
        try:
            with transaction(conn):  # odrzucona seria nie zostawia kredytu zapisanego w połowie
                saved_id = loan.save(
                    conn,
                    loan_id=loan_id,
                    name=field.get("name", ""),
                    principal=field.get("principal"),
                    principal_date=field.get("principal_date"),
                    reference_rate=field.get("reference_rate"),
                    margin=field.get("margin"),
                    installment_kind=field.get("installment_kind", ""),
                    last_payment_date=field.get("last_payment_date"),
                    payment_day=field.get("payment_day"),
                    installment=field.get("installment"),
                    rate_reset_date=field.get("rate_reset_date"),
                    reference_index=field.get("reference_index"),
                    reset_months=field.get("reset_months"),
                    day_count=field.get("day_count"),
                    round_installment=field.get("round_installment"),
                    first_payment_date=field.get("first_payment_date"),
                    compare_loan_id=field.get("compare_loan_id"),
                )
                sid = field.get("series_id", "")
                loan.set_series(conn, saved_id, int(sid) if sid.isdigit() else None)
        except (loan.LoanError, S.SeriesError) as exc:
            back = f"/loan?edit={loan_id}" if loan_id else "/loan"
            return panel.redirect(request, back, str(exc), "error")
        if loan.get(conn, saved_id).compare_loan_id is not None:
            panel.service.watch_wibor_soon()
        return panel.redirect(request, "/loan", "Zapisano kredyt.")

    @r.post("/loan")
    async def add(request: Request) -> Response:
        return await save(request, None)

    @r.post("/loan/{loan_id}")
    async def change(request: Request, loan_id: int) -> Response:
        return await save(request, loan_id)

    @r.post("/loan/{loan_id}/bank-schedule")
    async def bank_upload(request: Request, loan_id: int, file: UploadFile) -> Response:
        """PDF z harmonogramem banku: odczyt i podgląd; zapis dopiero po zatwierdzeniu."""
        data = await file.read(MAX_PDF + 1)
        try:
            if len(data) > MAX_PDF:
                raise loan.LoanError("Plik jest za duży na harmonogram (limit 5 MB).")
            loan_bank.stage(
                conn, loan_id, loan_bank.parse(await asyncio.to_thread(loan_bank.pdf_text, data))
            )
        except loan.LoanError as exc:
            return panel.redirect(request, "/loan", str(exc), "error")
        return panel.redirect(
            request, f"/loan#bank-{loan_id}", "Odczytano harmonogram — sprawdź i zatwierdź."
        )

    @r.post("/loan/{loan_id}/bank-schedule/confirm")
    async def bank_confirm(request: Request, loan_id: int) -> Response:
        form = await request.form()
        sid = str(form.get("insurance_series_id", ""))
        try:
            bank = loan_bank.staged(conn, loan_id)
            if bank is None:
                raise loan.LoanError("Nie ma odczytanego harmonogramu do zatwierdzenia.")
            series_id = int(sid) if re.fullmatch("[0-9]{1,18}", sid) else None
            if series_id is not None and S.get(conn, series_id).direction != "out":
                raise loan.LoanError("Ubezpieczenie to seria wydatkowa.")
            with transaction(conn):
                loan_bank.apply(conn, loan_id, bank, series_id, panel.service.now().date())
        except (loan.LoanError, S.SeriesError) as exc:
            return panel.redirect(request, "/loan", str(exc), "error")
        return panel.redirect(request, "/loan", "Zapisano harmonogram z banku.")

    @r.post("/loan/{loan_id}/bank-schedule/cancel")
    async def bank_cancel(request: Request, loan_id: int) -> Response:
        loan_bank.discard(conn, loan_id)
        return panel.redirect(request, "/loan", "Odrzucono odczytany harmonogram.")

    @r.post("/loan/{loan_id}/compare-reset")
    async def compare_reset(request: Request, loan_id: int) -> Response:
        form = await request.form()
        try:
            loan.set_compared_reset(conn, loan_id, str(form.get("rate_reset_date", "")))
        except loan.LoanError as exc:
            return panel.redirect(request, "/loan", str(exc), "error")
        panel.service.watch_wibor_soon()
        return panel.redirect(request, "/loan", "Zapisano datę zmiany oprocentowania.")

    @r.get("/loan/{loan_id}/calc", response_class=HTMLResponse)
    async def calc(request: Request, loan_id: int) -> HTMLResponse:
        """Wynik kalkulatora scenariuszy (htmx): parametry z formularza w query string."""
        q = request.query_params

        def amount(name: str) -> Decimal | None:
            return money.parse(q.get(name))

        try:
            lo = loan.get(conn, loan_id)
            today = panel.service.now().date()
            principal = loan.summary(lo, loan_bank.effective(conn, lo), today).principal
            variant = q.get("variant", "shorten")
            if variant not in ("shorten", "lower"):
                raise loan.LoanError("Wybierz wariant: skrócenie okresu albo niższa rata.")
            since = date.fromisoformat(q["since"]) if q.get("since") else None
            margin = q.get("margin", "").strip()  # stopa do 5 miejsc, nie kwota
            scen = Scenario(
                lump=min(max(amount("lump") or ZERO, ZERO), principal),
                monthly=max(amount("monthly") or ZERO, ZERO),
                variant=variant,
                wibor_delta=amount("wibor_delta") or ZERO,
                wibor_from=since,
                margin=loan.parse_percent(margin, "marżę") if margin else None,
                margin_from=since,
            )
            accounts = savings.all_accounts(conn)
            acc = loan_sim.account_for(
                accounts[0] if accounts else None,
                amount("savings_rate"),
                q.get("always_promo") == "1",
            )
            months = int(q["months"]) if q.get("months") else None
            sim = loan_sim.simulate(lo, scen, today, acc, months)
            step = amount("wibor_step")
            if step not in loan_sim.STEPS:
                step = loan_sim.STEPS[0]
            table_open = q.get("table") == "1"
            schedule_open = q.get("schedule") == "1"
            table = loan_sim.variants(lo, scen, today, step) if sim and table_open else []
            # raty z banku po dniu, do różnicy raty w rozwiniętym harmonogramie
            bank = {i.day: i for i in loan.schedule(lo)} if schedule_open else {}
        except (loan.LoanError, money.AmountError, ValueError) as exc:
            return panel.partial(
                request, "_loan_calc.html", error=str(exc) or "Nieprawidłowe dane."
            )
        return panel.partial(
            request,
            "_loan_calc.html",
            error=None,
            sim=sim,
            table=table,
            table_open=table_open,
            schedule_open=schedule_open,
            bank=bank,
            step=step,
            scen=scen,
            months=months,
            index_label=loan.INDEXES[lo.reference_index],
            form_id=f"calc-form-{loan_id}",
        )

    @r.post("/loan/{loan_id}/archive")
    async def archive(request: Request, loan_id: int) -> Response:
        try:
            loan.archive(conn, loan_id)
        except loan.LoanError as exc:
            return panel.redirect(request, "/loan", str(exc), "error")
        return panel.redirect(request, "/loan", "Zarchiwizowano kredyt.")

    return r
