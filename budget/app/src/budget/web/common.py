"""Wspólne dla ekranów panelu: szablony, filtry formatujące, komunikaty, przekierowania."""

from __future__ import annotations

from datetime import date, datetime
from html import escape
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from budget import __version__, bank_logos, money, nav_layout, store_logos, summary
from budget.categorize.rules import OPS as RULE_OPS
from budget.logging_utils import mask_iban
from budget.service import Service
from budget.spending import month_label
from budget.suggest import engine as suggest
from budget.timing import timed

HERE = Path(__file__).parent
KIND_LABELS = {
    "card": "karta",
    "card_refund": "zwrot (karta)",
    "blik": "BLIK",
    "blik_refund": "zwrot BLIK",
    "phone_transfer": "przelew na telefon",
    "transfer_in": "przelew przych.",
    "transfer_out": "przelew wych.",
    "standing_order": "zlecenie stałe",
    "direct_debit": "polecenie zapłaty",
    "cash": "gotówka",
    "loan": "kredyt",
    "card_repayment": "spłata karty",
    "fee": "opłata",
    "interest": "odsetki",
    "other": "inne",
}
ACCOUNT_KINDS = {
    "current": "rachunek",
    "card": "karta kredytowa",
    "fx": "rachunek walutowy",
    "savings": "oszczędnościowe",
    "other": "inne",
}


def fmt_ts(value: str | None, tz: Any) -> str:
    if not value:
        return "—"
    return datetime.fromisoformat(value).astimezone(tz).strftime("%d.%m %H:%M")


def fmt_date(value: str | None) -> str:
    """`2026-10-01` → `01.10.2026`."""
    if not value:
        return "—"
    try:
        return date.fromisoformat(value[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return value


fmt_money = money.pl


def plural(n: int, *forms: str) -> str:
    """Forma po liczbie n: (1, 2–4 bez 12–14, reszta), np. transakcja/transakcje/transakcji."""
    if n == 1:
        return forms[0]
    return forms[1] if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else forms[2]


def bank_logo(name: str | None, base: str = "") -> Markup:
    """Logo banku przy jego nazwie: `<img>` z pliku albo monogram; pusta nazwa → nic."""
    clean = " ".join((name or "").split())
    if not clean:
        return Markup("")
    slug = bank_logos.slug_for(clean)
    if slug:
        return Markup(
            f'<img class="bank-logo" alt="" '
            f'src="{escape(base)}/static/banks/{slug}.svg?v={__version__}">'
        )
    return Markup(bank_logos.monogram_svg(clean))


def store_logo(chain: str | None, base: str = "") -> Markup:
    """Logo sieci przy paragonie; nieznana sieć → nic."""
    slug = store_logos.slug_for(chain)
    if not slug:
        return Markup("")
    return Markup(
        f'<img class="store-logo" alt="{slug.capitalize()}" '
        f'src="{escape(base)}/static/stores/{slug}.svg?v={__version__}">'
    )


class Panel:
    """Stan i pomocnicze funkcje ekranów; jeden użytkownik, więc komunikat „flash” to lista."""

    def __init__(self, service: Service) -> None:
        self.service = service
        self.conn = service.conn
        self.flash: list[tuple[str, str]] = []
        t = Jinja2Templates(directory=HERE / "templates")
        t.env.filters["money"] = fmt_money
        t.env.filters["plural"] = plural
        t.env.filters["ts"] = lambda v: fmt_ts(v, service.tz)
        t.env.filters["iban"] = mask_iban
        t.env.filters["pldate"] = fmt_date
        t.env.filters["bank_logo"] = bank_logo
        t.env.filters["store_logo"] = store_logo
        t.env.filters["when"] = summary.when
        t.env.globals["version"] = __version__
        t.env.globals["kind_labels"] = KIND_LABELS
        t.env.globals["rule_ops"] = RULE_OPS
        t.env.globals["account_kinds"] = ACCOUNT_KINDS
        t.env.globals["month_label"] = month_label
        t.env.globals["ai_candidates"] = self.ai_candidates
        self.templates = t

    def ai_candidates(self, merchant: str | None, direction: str) -> list[suggest.Candidate]:
        """Kandydaci kategorii z AI dla sprzedawcy (pusto, gdy AI wyłączone albo brak)."""
        if not merchant or not self.service.settings.ai_enabled:
            return []
        return suggest.candidates(self.conn, merchant, direction)

    @staticmethod
    def base(request: Request) -> str:
        return request.headers.get("x-ingress-path", "").rstrip("/")

    def render(self, request: Request, name: str, **ctx: Any) -> HTMLResponse:
        messages = list(self.flash)
        self.flash.clear()
        with timed("inbox"):
            inbox_items = self.service.inbox()
        nav_pinned, nav_groups = nav_layout.groups(
            [t for t in nav_layout.layout.load(self.conn) if not t.hidden]
        )
        with timed("template"):
            return self.templates.TemplateResponse(
                request,
                name,
                {
                    "base": self.base(request),
                    "messages": messages,
                    "page": name.removesuffix(".html"),
                    "inbox_items": inbox_items,
                    "inbox_count": len(inbox_items),
                    "nav_pinned": nav_pinned,
                    "nav_groups": nav_groups,
                    "tab_defs": nav_layout.TABS,
                    **ctx,
                },
            )

    def partial(self, request: Request, name: str, **ctx: Any) -> HTMLResponse:
        """Fragment dla htmx (bez komunikatów i bez strony bazowej)."""
        return self.templates.TemplateResponse(request, name, {"base": self.base(request), **ctx})

    def redirect(
        self, request: Request, path: str, message: str | None = None, level: str = "ok"
    ) -> Response:
        if message:
            self.flash.append((level, message))
        return RedirectResponse(f"{self.base(request)}{path}", status_code=303)
