"""Centrum powiadomień panelu (dzwonek, M5b): wszystko, co czeka na decyzję użytkownika.

Każdy dostawca to jedna funkcja zwracająca karty `Item`; nowe źródło = nowa funkcja
w `PROVIDERS`. Stan liczony na bieżąco, bez „przeczytane” — karta znika, gdy sprawa zostanie
załatwiona (transakcje skategoryzowane, propozycja serii potwierdzona albo odrzucona…).

Uzgodnienie salda (`ledger.check_balances`) jest kosztowne, a dzwonek liczy się przy każdej
stronie — wynik jest zapamiętany, dopóki nie zmienią się transakcje, migawki sald ani baza
kontroli (`BalanceMemo`).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from budget import (
    alerts,
    card,
    invest,
    invest_sources,
    invoice_link,
    invoices,
    ledger,
    loan,
    loan_bank,
    loan_compare,
    loan_sim,
    money,
    notifications,
    promo_track,
    promo_watch,
    promo_watch_velo,
    refunds,
    review,
    rotation,
    savings,
    sessions,
    stocks,
    summary,
    sync_service,
    warranty,
    wibor,
)
from budget.forecast import Forecast
from budget.recurring import changes, schedule, series
from budget.snapshot import Snapshot
from budget.spending import add_months, month_label, month_start
from budget.storage import db
from budget.timing import timed

Severity = Literal["info", "warn", "error"]
DISMISSED_KEY = "inbox_dismissed"  # kv: klucze ręcznie ukrytych kart (`Item.key`)
DELETED_KEY = "inbox_deleted"  # kv: klucze kart usuniętych na stałe (bez przywracania)
CONSENT_DAYS = 30  # zgoda kończy się za mniej niż tyle dni → karta (push wg opcji add-onu)


@dataclass(frozen=True)
class Item:
    kind: str
    title: str
    count: int
    link: str  # ścieżka panelu (bez prefiksu Ingress)
    severity: Severity = "info"
    detail: str = ""

    @property
    def key(self) -> str:
        """Tożsamość karty przy ukrywaniu: zmiana tytułu (np. nowa edycja) to nowa karta."""
        return f"{self.kind}|{self.title}"


@dataclass(frozen=True)
class Context:
    now: datetime
    snap: Snapshot
    forecast: Forecast | None = None

    @property
    def today(self) -> date:
        return self.now.date()


class BalanceMemo:
    """Ostatni wynik `check_balances` z sygnaturą stanu bazy, od której zależy."""

    def __init__(self) -> None:
        self._key: tuple[object, ...] | None = None
        self._value: list[ledger.BalanceCheck] = []

    def get(self, conn: sqlite3.Connection) -> list[ledger.BalanceCheck]:
        key = tuple(
            conn.execute(
                "SELECT (SELECT count(*) FROM txn), (SELECT max(updated_at) FROM txn), "
                "(SELECT max(fetched_at) FROM balance_snapshot), "
                "(SELECT max(set_at) FROM reconcile_base), (SELECT count(*) FROM csv_row)"
            ).fetchone()
        )
        if key != self._key:
            self._value = ledger.check_balances(conn)
            self._key = key
        return self._value


def uncategorized(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Bieżący miesiąc zawsze (gdy ma nieskategoryzowane), poprzedni — dopóki je ma."""
    current = month_start(ctx.today)
    out = []
    for start in (current, add_months(current, -1)):
        end = add_months(start, 1)
        count = int(
            conn.execute(
                "SELECT count(*) FROM txn t JOIN account a ON a.id = t.account_id "
                f"WHERE {review.PENDING_WHERE} AND coalesce(t.tx_date, t.booking_date) >= ? "
                "AND coalesce(t.tx_date, t.booking_date) < ?",
                (start.isoformat(), end.isoformat()),
            ).fetchone()[0]
        )
        if count:
            out.append(
                Item(
                    "uncategorized",
                    f"Bez kategorii — {month_label(start)}",
                    count,
                    f"/review?month={start:%Y-%m}",
                    "warn" if start < current else "info",
                    "Transakcje czekają na kategorię w kolejce „Do przejrzenia”.",
                )
            )
    return out


def operational(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Zgoda bankowa, nieudane synchronizacje, rozbieżność uzgodnienia salda."""
    failures = sync_service.bank_failures(conn)
    alerts = notifications.evaluate(
        sessions.current_all(conn),
        bank_failures=failures,
        manual_sync_needed=sync_service.manual_sync_needed(conn),
        warning_days=CONSENT_DAYS,
        now=ctx.now,
        failures_to_alert=1,
    )
    titles = {
        "session_inactive": ("Zgoda bankowa nieaktywna", "/bank", "error"),
        "consent_expiring": ("Zgoda bankowa wkrótce wygasa", "/bank", "warn"),
        "sync_failures": ("Nieudane synchronizacje", "/status", "error"),
        "manual_sync": ("Synchronizacja niepełna", "/status", "warn"),
    }
    out = []
    for alert in alerts:
        prefix, _, bank = alert.key.partition(":")
        title, link, severity = titles[prefix]
        if bank:
            title = f"{title} — {bank}"
        count = failures.get(bank, 1) if prefix == "sync_failures" else 1
        out.append(Item(alert.key, title, count, link, severity, alert.message))  # type: ignore[arg-type]
    bad = [c for c in memo.get(conn) if not c.ok]
    if bad:
        out.append(
            Item(
                "balance",
                "Rozbieżność uzgodnienia salda",
                len(bad),
                "/#reconcile",
                "warn",
                "Saldo z banku nie zgadza się z księgą — szczegóły na ekranie Status.",
            )
        )
    return out


def new_series(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    count = series.count_proposed(conn)
    if not count:
        return []
    return [
        Item(
            "series_proposed",
            "Nowe płatności cykliczne",
            count,
            "/recurring",
            "info",
            "Wykryte serie czekają na potwierdzenie albo odrzucenie.",
        )
    ]


SERIES_CHANGES = {
    changes.AMOUNT: ("series_amount", "Inna kwota płatności cyklicznej", "info"),
    changes.LATE: ("series_late", "Spóźniona płatność cykliczna", "warn"),
    changes.STOPPED: ("series_stopped", "Płatność cykliczna chyba ustała", "warn"),
}


def series_changes(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Jedna karta na rodzaj zmiany serii (szczegóły i decyzje: `/recurring#changes`)."""
    found = changes.for_db(ctx.snap, ctx.today)
    out = []
    for kind, (item_kind, title, severity) in SERIES_CHANGES.items():
        mine = [c for c in found if c.kind == kind]
        if mine:
            names = ", ".join(sorted({c.series.name for c in mine}))
            out.append(
                Item(item_kind, title, len(mine), "/recurring#changes", severity, names)  # type: ignore[arg-type]
            )
    return out


RENEWAL_DAYS = 30  # karta „Przed odnowieniem” od tylu dni przed terminem rocznej płatności (M39 E3)
RENEWAL_YOY_DAYS = (270, 460)  # odstęp od ostatniej płatności, przy którym zmiana jest „r/r”


def _yoy(paid: list[series.Candidate], last: series.Candidate) -> str:
    """Zmiana kwoty `last` wobec płatności sprzed roku; pusta bez takiej płatności."""
    low, high = RENEWAL_YOY_DAYS
    earlier = [t for t in paid if t.amount and low <= (last.day - t.day).days <= high]
    if not earlier:
        return ""
    before = abs(max(earlier, key=lambda t: t.day).amount)
    diff = abs(last.amount) - before
    if diff == 0:
        return " — bez zmian r/r"
    sign = "+" if diff > 0 else "−"
    pct = (abs(diff) / before * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return f" — {sign}{money.pl(abs(diff), 'PLN')} ({sign}{pct}%) r/r"


def renewals(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Roczna płatność wydatkowa do `RENEWAL_DAYS` dni przed terminem: kwota i zmiana r/r."""
    overrides = schedule.overrides_from_db(conn)
    out = []
    for s in series.all_series(conn, ("active",)):
        if s.cadence != "Y" or s.direction != "out":
            continue
        paid = ctx.snap.members().get(s.id, [])
        due = schedule.next_due(s, paid, ctx.today, overrides)
        if due is None:
            continue
        days = (due - ctx.today).days
        if days > RENEWAL_DAYS:
            continue
        if any(abs((t.day - due).days) <= schedule.MATCH_DAYS for t in paid):
            continue  # ten termin już zapłacony
        last = max(paid, key=lambda t: t.day)
        amount = money.pl(abs(last.amount), "PLN")
        detail = f"Termin {summary.when(days)}. Ostatnio {amount}{_yoy(paid, last)}."
        title = f"Przed odnowieniem: {s.name} ({due:%d.%m.%Y})"
        out.append(Item(f"renewal:{s.id}", title, 1, "/recurring", "info", detail))
    return out


def card_payments(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Płatności kartą do przypisania osobie (zawsze) i braki do progu (ostatnie dni miesiąca)."""
    cm = card.month_status(conn, ctx.today)
    if not cm:
        return []
    window = card.in_remind_window(ctx.today)
    out = []
    if cm.unassigned:
        out.append(
            Item(
                "card_assign",
                "Karta kredytowa: płatności do przypisania",
                cm.unassigned,
                "/card",
                "warn" if window else "info",
                "Nieprzypisana płatność kartą nie liczy się do progu zwolnienia z opłaty nikomu.",
            )
        )
    if window:
        detail = (
            f"Do {cm.last_day:%d.%m} potrzeba {cm.threshold} płatności kartą, inaczej bank "
            "pobierze opłatę. BLIK się nie liczy."
        )
        out += [
            Item(
                "card_payments",
                f"Karta kredytowa: {'' if cm.shared else h.name + ' — '}brakuje płatności",
                h.missing,
                "/card",
                "warn",
                detail,
            )
            for h in cm.holders
            if h.missing
        ]
    return out


def card_due(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Kwota z zamkniętego cyklu karty do spłaty — od 1. dnia, warn od przypomnień i po terminie."""
    cd = card.due_status(conn, ctx.today)
    if not cd or not cd.left:
        return []
    if cd.overdue:
        title, detail = "Karta kredytowa: spłata po terminie", f"Termin minął {cd.due:%d.%m}."
    else:
        title = "Karta kredytowa: do spłaty"
        detail = f"Termin {cd.due:%d.%m} — {summary.when(cd.days_left)}."
    return [
        Item(
            "card_due",
            f"{title} {money.pl(cd.left, 'PLN')}",
            1,
            "/card",
            "warn" if cd.soon else "info",
            detail + " Kwota liczona ostrożnie — może być nieco wyższa niż w banku.",
        )
    ]


def card_limit_check(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Nadpłata ponad limit karty bez wpływów na kartę — limit w ustawieniach pewnie za niski."""
    account = card.card_account(conn)
    if account is None:
        return []
    itav = ledger.latest_balances(conn, account).get("ITAV")
    sus = card.suspect_limit(
        conn, ctx.today, Decimal(itav["amount"]) if itav else None, card.get_limit(conn)
    )
    if sus is None:
        return []
    detail = (
        f"Ustawiony limit {money.pl(sus.limit, 'PLN')}, bank pokazuje dostępne "
        f"{money.pl(sus.available, 'PLN')} — nadpłata {money.pl(sus.overpaid, 'PLN')} "
        "bez wpływów na kartę. Prognoza jej nie liczy."
    )
    return [Item("card_limit_check", "Sprawdź limit karty", 1, "/card", "warn", detail)]


def forecast_low(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Najniższe wolne środki przed wypłatą poniżej bufora (`forecast_buffer`, domyślnie 0)."""
    fc = ctx.forecast
    if fc is None or fc.low_day is None or not fc.below_buffer:
        return []
    title = (
        "Prognoza: wolne środki poniżej bufora" if fc.buffer else "Prognoza: zabraknie do wypłaty"
    )
    detail = f"Najniższy punkt {fc.low_day:%d.%m}: {summary.zl(fc.low)}"
    if fc.buffer:
        detail += f" (bufor {summary.zl(fc.buffer)})"
    return [Item("forecast_low", title, 1, "/", "warn", detail)]


PIGGY_REMIND_DAYS = 5  # przypomnienie o odłożeniu do skarbonek tyle dni przed wypłatą (M10 E1)


def piggy_transfer(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Nieprzelane odłożenie do skarbonek, gdy do wypłaty zostało mniej niż `PIGGY_REMIND_DAYS`."""
    fc = ctx.forecast
    if fc is None or fc.payday is None or not fc.piggy_out or fc.days_left >= PIGGY_REMIND_DAYS:
        return []
    detail = f"Do wypłaty {fc.payday:%d.%m} przelej na konta-cele {summary.zl(fc.piggy_out)}."
    return [Item("piggy_transfer", "Odłóż do skarbonek", 1, "/piggy", "info", detail)]


def savings_promo(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Promocyjna stopa konta oszczędnościowego kończy się za `PROMO_REMIND_DAYS[0]` dni."""
    out = []
    for acc in savings.all_accounts(conn):
        days = acc.promo_days_left(ctx.today)
        if days is None or days > savings.PROMO_REMIND_DAYS[0]:
            continue
        detail = f"Stopa {acc.promo_rate}% do {acc.promo_until:%d.%m}"
        detail += f", potem {acc.base_rate or 0}% — rozważ przeniesienie środków."
        title = f"Promocja konta „{acc.name}” kończy się {summary.when(days)}"
        out.append(
            Item(
                "savings_promo", title, 1, "/piggy#savings", "warn" if days <= 3 else "info", detail
            )
        )
    return out


def savings_interest_due(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Pierwsze dni miesiąca: konto oszczędnościowe bez API czeka na wpis odsetek za poprzedni
    miesiąc (zastępuje szacunek)."""
    if ctx.today.day > 7:
        return []
    first = ctx.today.replace(day=1)
    prev = first - timedelta(days=1)
    out = []
    for acc in savings.all_accounts(conn):
        if (
            savings.linked_ledger_id(conn, acc) is not None
            or (acc.base_rate is None and acc.promo_rate is None)
            or acc.opening_date >= first
            or any(e.month == f"{prev:%Y-%m}" for e in savings.interest_entries(conn, acc.id))
            or savings.estimate(conn, acc, ctx.today).total <= 0
        ):
            continue
        title = f"Dopisz odsetki za {summary.MONTH_NAMES[prev.month - 1]} na koncie „{acc.name}”"
        link = f"/piggy#savings-{acc.id}"
        detail = "Wpisz kwotę z aplikacji banku — zastąpi szacunek."
        out.append(Item("savings_interest", title, 1, link, "info", detail))
    return out


PROMO_BELL_DAYS = 10  # karta „wyzeruj KOP” od tylu dni przed początkiem okna badania (E7)


def promo_cards(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Monitor edycji promocji Profit: okno badania sald, otwarte przystępowanie, błąd odczytu."""
    watch = promo_watch.load(conn)
    if watch is None:
        return []
    out = []
    link = "/piggy#promo"
    if watch.error_since and (ctx.now - watch.error_since).days >= promo_watch.ERROR_ALERT_DAYS:
        since = f"{watch.error_since:%d.%m}"
        detail = f"Od {since}: {watch.error}. Sprawdź datę badania sald na stronie banku."
        out.append(
            Item(
                "promo_error",
                "Nie mogę odczytać regulaminu promocji Profit",
                1,
                link,
                "warn",
                detail,
            )
        )
    ed, today = watch.edition, ctx.today
    if ed is None:
        return out
    start, end = ed.window()
    if today > ed.deadline:
        detail = (
            f"Badanie sald mogło już być ({start:%d.%m}–{end:%d.%m}); sprawdzę regulamin jutro."
        )
        out.append(
            Item(
                "promo_wait",
                f"Profit: czekam na regulamin edycji {ed.number + 1}",
                1,
                link,
                "info",
                detail,
            )
        )
        return out
    if ed.baseline < today:
        title = f"Profit, edycja {ed.number}: wpłać nowe środki do {ed.deadline:%d.%m}"
        out.append(Item("promo_intake", title, 1, link, "info", "Dzień badania sald już minął."))
    days = ed.days_to_window(today)
    if days <= PROMO_BELL_DAYS:
        title = f"Profit: wyzeruj KOP przed badaniem sald edycji {ed.number + 1}"
        detail = (
            f"Badanie wypadnie prawdopodobnie {start:%d.%m}–{end:%d.%m} (prognoza; datę poda bank)."
        )
        severity: Severity = "warn" if days <= max(summary.PROMO_PUSH_DAYS) else "info"
        out.append(Item("promo_window", title, 1, link, severity, detail))
    return out


def _pct(x: float) -> str:
    return f"{x:g}".replace(".", ",") + "%"


def velo_promo_cards(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Monitor regulaminu Velobanku (M32 E3): karta „nowa edycja" do wglądu, wstrzymanie, błąd."""
    watch = promo_watch_velo.load(conn)
    if watch is None:
        return []
    link = "/piggy#velo"
    out = []
    if watch.held:
        detail = f"{watch.error}. Rekomendacja rotacji wstrzymana do poprawnego odczytu."
        since = f" (od {watch.error_since:%d.%m})" if watch.error_since else ""
        title = f"Velobank: nie rozumiem regulaminu{since} — rekomendacja wstrzymana"
        out.append(Item("velo_held", title, 1, link, "warn", detail))
    elif watch.error_since and (ctx.now - watch.error_since).days >= promo_watch.ERROR_ALERT_DAYS:
        detail = f"Od {watch.error_since:%d.%m}: {watch.error}. Sprawdź warunki na stronie banku."
        title = f"Nie mogę odczytać regulaminu promocji Velobanku (od {watch.error_since:%d.%m})"
        out.append(Item("velo_error", title, 1, link, "warn", detail))
    o = watch.offer
    if not watch.new_edition or o is None or ctx.today > o.ends_by():
        return out
    ways = ", ".join({"card": "karta", "blik": "BLIK"}[m] for m in o.methods)
    detail = (
        f"Stawka {_pct(o.promo_rate)} (bez warunku {_pct(o.base_rate)}) do {o.cap // 1000} tys. zł,"
        f" gdy w miesiącu min. {o.min_transactions} transakcji bezgotówkowych ({ways})."
        f" Wpłata nowych środków do {o.join_until:%d.%m.%Y}, okres {o.days} dni."
        " Odczytane automatycznie — porównaj z regulaminem; nic nie zostało zapisane na koncie."
    )
    title = f"Velobank: nowa edycja promocji {o.label} — sprawdź warunki"
    out.append(Item("velo_new_edition", title, 1, link, "info", detail))
    return out


def rotation_card(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Koniec promocji Velobanku blisko: dokąd przelać środki (M32 E4); bez edycji — brak karty."""
    rec = rotation.recommend(conn, ctx.today, ctx.snap.savings_ids())
    if rec is None:
        return []
    title = f"Velobank: przelej {summary.zl(rec.amount)} na {rec.account} (+{summary.zl(rec.gain)})"
    severity: Severity = "warn" if rec.days_left <= 7 else "info"
    return [Item("rotation", title, 1, "/invest#promos", severity, rec.text)]


def loan_rate(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Rata kredytu w księdze inna niż w harmonogramie — zmienił się wskaźnik albo marża (M9 E2)."""
    out = []
    for lo in loan.all_loans(conn):
        if lo.series_id is None:
            continue
        paid = ctx.snap.members().get(lo.series_id, [])
        if not paid:
            continue
        rows = loan.history(conn, lo) + loan_bank.effective(conn, lo)
        d = loan.drift(rows, paid[-1].day, abs(paid[-1].amount))
        if d is None:
            continue
        detail = (
            f"Rata {d.day:%d.%m}: {summary.zl(d.paid)} w banku, {summary.zl(d.expected)} w "
            f"harmonogramie. Zmienił się {loan.INDEXES[lo.reference_index]} lub marża? "
            "Wpisz nowy kapitał i stopę."
        )
        out.append(
            Item(
                "loan_rate",
                f"{lo.name}: rata inna niż w harmonogramie",
                1,
                f"/loan?edit={lo.id}#edit-loan",
                "warn",
                detail,
            )
        )
    return out


def loan_reset(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Bank zmienił oprocentowanie (wskaźnik): kredyt w panelu jest sprzed zmiany (M9 E4) albo
    właśnie przeliczył go add-on (M41 E3b)."""
    out = []
    for lo in loan.all_loans(conn):
        fc = loan_sim.pending(conn, lo, ctx.today)
        if fc is None:
            if done := loan_sim.repriced(conn, lo, ctx.today, summary.LOAN_RESET_DAYS):
                detail = (
                    f"{loan.INDEXES[done.index]} {loan.fmt_rate(done.quote)}% "
                    f"z {done.quote_day:%d.%m}: "
                    f"przeliczono, nowa rata {summary.zl(done.installment)} "
                    f"zamiast {summary.zl(done.previous)}."
                )
                rate = loan.fmt_rate(done.rate)
                title = f"{lo.name}: od {done.reset:%d.%m} nowe oprocentowanie {rate}%"
                out.append(Item("loan_reset", title, 1, f"/loan#loan-{lo.id}", "info", detail))
            continue
        detail = (
            f"{loan.INDEXES[fc.index]} {loan.fmt_rate(fc.wibor)}% z {fc.quote_day:%d.%m}: "
            f"rata ≈ {summary.zl(fc.installment)} "
            f"zamiast {summary.zl(fc.current)}. Wpisz nowy kapitał, stopę i ratę z banku."
        )
        title = f"{lo.name}: od {fc.reset:%d.%m} nowe oprocentowanie {loan.fmt_rate(fc.rate)}%"
        out.append(Item("loan_reset", title, 1, f"/loan?edit={lo.id}#edit-loan", "warn", detail))
    return out


def wibor_error(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Odczyt notowań nie działa od kilku dni (M9 E4): prognoza raty jest nieaktualna. Tylko
    wskaźniki, na których są kredyty, i te czytane dla porównań odsetek."""
    out = []
    loans = loan.all_loans(conn)
    compared = loan_compare.fixing_days(conn, loans, ctx.today)
    for index in sorted({lo.reference_index for lo in loans} | compared.keys()):
        err = wibor.error(conn, index)
        if err is None or (ctx.now - err[1]).days < wibor.ERROR_ALERT_DAYS:
            continue
        title = f"Nie mogę odczytać {loan.INDEXES[index]}"
        detail = f"Od {err[1]:%d.%m}: {err[0]}. Ekran Kredyt może liczyć ze starych notowań."
        out.append(Item("wibor_error", title, 1, "/loan", "warn", detail))
    return out


def invest_source_error(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Odczyt ofert z sieci nie działa od kilku dni (M22 E2): lista ofert agenta się starzeje."""
    err = invest_sources.error(conn)
    if err is None or (ctx.now - err[1]).days < invest_sources.ERROR_ALERT_DAYS:
        return []
    detail = (
        f"Od {err[1]:%d.%m}: {err[0]}. "
        f"Stawek starszych niż {invest.STALE_DAYS} dni agent nie porównuje."
    )
    return [
        Item(
            "invest_source_error",
            "Nie mogę pobrać ofert inwestycyjnych",
            1,
            "/invest",
            "warn",
            detail,
        )
    ]


def invest_better_offer(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Potwierdzona lokata albo konto bije obecne miejsce o próg z ustawień agenta (M22 E4)."""
    out = []
    for b in invest.better_offers(conn, ctx.today, invest.load_settings(conn)):
        o = b.offer
        rate = format(o.rate.normalize(), "f")
        detail = (
            f"{o.bank}: {rate}% zamiast obecnego oprocentowania „{b.holder}” — "
            f"ok. {summary.zl(b.gain)} więcej rocznie netto. Sprawdź warunki oferty"
            + (f" — lokata zamraża środki na {o.months or 12} mies." if o.kind == "deposit" else "")
            + (f" — promocja trwa {o.months} mies." if o.kind == "account" and o.months else "")
            + "."
        )
        title = f"Lepsza oferta: {o.bank} {rate}%"
        out.append(Item("invest_better_offer", title, 1, "/invest#offers", "info", detail))
    return out


def invest_maturity(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Lokata się kończy albo obligacje są do wykupu w ciągu dwóch tygodni (M22 E4)."""
    out = []
    for a in invest.maturities(conn, ctx.today):
        assert a.maturity is not None
        title = f"{a.name}: termin {a.maturity:%d.%m}"
        detail = (
            f"{summary.zl(a.amount)} — {summary.when((a.maturity - ctx.today).days)}. "
            "Zdecyduj, gdzie przenieść środki."
        )
        out.append(Item("invest_maturity", title, 1, "/invest#assets", "warn", detail))
    return out


VEST_SOON_DAYS = 14


def vest_soon(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Vesting akcji w ciągu dwóch tygodni: niezawiązane przejdą do wartości rynkowej (M11 E3)."""
    held = stocks.load(conn)
    if held is None or held.next_vest is None or held.next_vest_qty is None:
        return []
    days = (held.next_vest - ctx.today).days
    if not 0 <= days <= VEST_SOON_DAYS:
        return []
    value = (held.next_vest_qty * held.price).quantize(money.CENT)
    title = f"Vesting akcji {held.next_vest:%d.%m}"
    detail = (
        f"{summary.when(days).capitalize()} przejdzie {held.next_vest_qty.normalize():f} akcji "
        f"≈ {summary.zl(value)}."
    )
    return [Item("vest_soon", title, 1, "/networth", "info", detail)]


def cashless_card(t: promo_track.Track, counter: promo_track.Condition, today: date) -> Item:
    """Karta „zrób jeszcze N transakcji”; warn w ostatnim tygodniu miesiąca lub edycji."""
    missing = counter.missing
    last = card.last_day(today)
    urgent = (last - today).days < 7 or t.days_left(today) < 7
    return Item(
        "promo_cashless",
        f"{t.bank}: zrób jeszcze {missing} transakcji bezgotówkowych",
        missing,
        "/invest#promos",
        "warn" if urgent else "info",
        f"{t.title}: {int(counter.progress or 0)} z {int(counter.target or 0)} w tym miesiącu "
        f"(karta, BLIK; bez przelewów własnych). Promocja do {t.end:%d.%m}.",
    )


def income_cards(t: promo_track.Track, income: promo_track.Condition, today: date) -> list[Item]:
    """Wymóg wpływu co miesiąc (M41): brak w tym miesiącu oraz zbliżający się lub miniony
    koniec okresu z warunkami, których pilnuje użytkownik."""
    out = []
    if t.income_missing(today):
        month = f"{summary.MONTH_NAMES[today.month - 1]} {today.year}"
        out.append(
            Item(
                "promo_income",
                f"{t.bank}: brakuje wpływu za {month}",
                1,
                "/invest#promos",
                "warn",
                f"{t.title}: {summary.income_state(income)}",
            )
        )
    days = t.days_left(today)
    if days <= promo_track.INCOME_END_DAYS:
        end = f"{t.end:%d.%m.%Y}"
        title = f"wymagane wpływy do {end}" if days >= 0 else f"okres wpływów minął {end}"
        manual = "; ".join(
            c.label for c in t.conditions if c.progress is None and c.kind != "income_month"
        )
        detail = f"{t.title}." + (f" Sprawdź sam: {manual}." if manual else "")
        out.append(Item("promo_income", f"{t.bank}: {title}", 1, "/invest#promos", "info", detail))
    return out


def steps_card(t: promo_track.Track, today: date) -> Item:
    """„Kroki z terminem” (M41): od dodania lista nieodhaczonych, po wszystkich „zamknij”.
    Tytuł zmienia się z progiem ostrzeżenia, więc karta ukryta wcześniej wraca."""
    name = f"{t.bank}: {t.title}"
    left = "; ".join(c.label for c in t.conditions if not c.met)
    severity: Severity = "info"
    days = t.days_left(today)
    if not left:
        title = f"{name} — kroki zrobione, zamknij"
        detail = "Wszystko odhaczone. Zamknij śledzenie w „Promocjach w toku”."
    else:
        end = f"{t.end:%d.%m.%Y}"
        title, detail = f"{name} — kroki do {end}", f"Zostało: {left}."
        if days < 0:
            title, severity = f"{name} — termin kroków minął {end}", "warn"
        elif days <= promo_track.STEPS_WARN_DAYS:
            title, severity = f"{name} — kończy się czas na kroki ({end})", "warn"
    return Item("promo_track", title, 1, "/invest#promos", severity, detail)


def promo_track_due(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Promocja w toku: warunki spełnione (odbierz premię) albo koniec blisko lub minął (M22 E5)."""
    out = []
    for t in promo_track.tracks(
        conn, status="active", today=ctx.today, savings_ids=ctx.snap.savings_ids()
    ):
        days = t.days_left(ctx.today)
        if t.steps:
            out.append(steps_card(t, ctx.today))
            continue
        income = t.monthly_income
        if income:
            out += income_cards(t, income, ctx.today)
        counter = t.cashless
        if counter and days >= 0:  # edycja z licznikiem miesięcznym (M32 E2): „zrób jeszcze N”
            if not counter.met and t.start <= ctx.today:  # przed startem edycji nic nie brakuje
                out.append(cashless_card(t, counter, ctx.today))
            continue
        if income or not t.remind(ctx.today):
            continue
        bonus = f" Premia {summary.zl(t.bonus)}." if t.bonus else ""
        severity: Severity = "warn"
        if t.met:
            title, detail, severity = (
                f"{t.bank}: warunki spełnione",
                f"Odbierz premię.{bonus}",
                "info",
            )
        elif days < 0 and t.reward_missing:
            title = f"{t.bank}: nagroda nie przyszła (termin {t.end:%d.%m.%Y})"
            detail = f"{t.title}: brak wpływu nagrody — sprawdź w banku.{bonus}"
        elif days < 0:
            title = f"{t.bank}: promocja się skończyła"
            detail = f"Termin minął {t.end:%d.%m} — oznacz wynik.{bonus}"
        else:
            left = "; ".join(c.label for c in t.conditions if not c.met) or "dodaj warunki"
            title = f"{t.bank}: promocja do {t.end:%d.%m}"
            detail = f"Koniec {summary.when(days)}. Zostało: {left}.{bonus}"
        out.append(Item("promo_track", title, 1, "/invest#promos", severity, detail))
    return out


INVOICE_SOON_DAYS = 3  # nowa faktura z bliskim terminem to ostrzeżenie (M37 E6)


def invoice_cards(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Faktury za media do zapłaty (ten sam zbiór co w prognozie): nowa albo po terminie."""
    out = []
    for bill in invoice_link.unpaid(conn):
        days = (bill.due_on - ctx.today).days if bill.due_on else None
        overdue = days is not None and days < 0
        what, kind = (
            ("Faktura po terminie", "invoice_overdue")
            if overdue
            else ("Nowa faktura", "invoice_new")
        )
        title = f"{what} {bill.label}: {money.pl(bill.amount, 'PLN')}"
        if bill.due_on:
            title += f" (termin {bill.due_on:%d.%m.%Y})"
        if overdue:
            detail = "Brak płatności w księdze, a termin minął."
        elif days is not None:
            detail = f"Termin płatności {summary.when(days)}."
        else:
            detail = "Do zapłaty, bez terminu płatności."
        severity: Severity = "warn" if days is not None and days <= INVOICE_SOON_DAYS else "info"
        out.append(Item(f"{kind}:{bill.invoice_id}", title, 1, "/faktury", severity, detail))
    return out


INVOICE_STALE_DAYS = 3  # źródła eksportują co noc; tyle ciszy to awaria (M37 E7)


def invoice_stale(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Źródło faktur przestało odświeżać plik: nowe faktury nie dotrą do prognozy ani dzwonka."""
    out = []
    for source, stamp in sorted(invoices.exported(conn).items()):
        day = date.fromisoformat(stamp)
        if (ctx.today - day).days < INVOICE_STALE_DAYS:
            continue
        name = "z poczty" if source == invoice_link.MAIL else invoice_link.label(source)
        title = f"Faktury {name}: brak nowych danych od {day:%d.%m.%Y}"
        detail = "Eksport źródła nie działa; nowe faktury mogą nie być widoczne."
        out.append(Item(f"invoice_stale:{source}", title, 1, "/faktury", "warn", detail))
    return out


def warranty_proposals(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Propozycje gwarancji z faktur czekające na decyzję (M40 E2)."""
    count = warranty.proposed_count(conn)
    if not count:
        return []
    return [
        Item(
            "warranty_proposals",
            f"Gwarancje do potwierdzenia: {count}",
            count,
            "/faktury/gwarancje",
            "info",
            "Propozycje z faktur czekają na dodanie albo odrzucenie.",
        )
    ]


def warranty_ending(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Aktywna gwarancja kończąca się w ciągu 30 dni (M40 E2); bez pusha."""
    out = []
    for w in warranty.ending(conn, ctx.today):
        assert w.ends_on is not None
        title = f"Kończy się gwarancja: {w.item} ({w.ends_on:%d.%m.%Y})"
        detail = (
            f"Koniec {summary.when((w.ends_on - ctx.today).days)}. "
            f"Kwota zakupu: {money.pl(w.amount, 'PLN')}."
        )
        kind = f"warranty_ending:{w.id}"
        out.append(Item(kind, title, 1, "/faktury/gwarancje", "info", detail))
    return out


def refund_item(r: refunds.Refund) -> Item:
    """Karta jednego zaległego zwrotu (M40 E2); ten sam tekst używa push."""
    title = (
        f"Brak zwrotu: {r.seller or 'bez nazwy'}, {money.pl(r.amount, r.currency)} "
        f"(termin {r.due_on:%d.%m.%Y})"
    )
    detail = (
        "Termin minął, a w księdze nie ma pasującego wpływu."
        if refunds.seller_key(r.seller)
        else "Termin minął. Tego zwrotu nie da się dopasować po nazwie: sprawdź wpływ i zamknij."
    )
    return Item(f"refund_overdue:{r.id}", title, 1, "/faktury/zwroty", "warn", detail)


def refund_overdue(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Oczekiwane zwroty po terminie (M40 E2)."""
    return [refund_item(r) for r in refunds.overdue(conn, ctx.today)]


ALERT_KIND_TITLES = {
    "large": "Duży wydatek",
    "double": "Możliwe podwójne obciążenie",
    "fee": "Nowa opłata bankowa",
}


def alert_item(a: alerts.Alert, minimum: int) -> Item:
    """Karta jednego alertu wydatków (M39 E1); ten sam tekst używa push (M39 E2)."""
    t = a.txn
    name = t.merchant or t.description or "bez nazwy"
    when = f"{t.day:%d.%m}"
    amount = money.pl(abs(t.amount), "PLN")
    title = f"{ALERT_KIND_TITLES[a.kind]}: {name}, {amount} ({when})"
    severity: Severity = "warn"
    if a.kind == "double":
        detail = f"Ta sama kwota z tego samego konta także {a.other_day:%d.%m}."
    elif a.kind == "fee":
        title = f"{ALERT_KIND_TITLES[a.kind]}: {amount} ({when})"
        detail = name
        severity = "info"
    elif a.usual is None:
        detail = f"Powyżej progu {summary.zl(Decimal(minimum))}; za mało historii do porównania."
    else:
        detail = f"Zwykle do {summary.zl(a.usual)} (95% wcześniejszych płatności)."
    start = a.other_day if a.kind == "double" and a.other_day else t.day
    link = (
        f"/transactions?account={t.facts.account_id}&date_from={start.isoformat()}"
        f"&date_to={t.day.isoformat()}&direction=out"
    )
    return Item(f"alert_{a.kind}:{t.id}", title, 1, link, severity, detail)


def spend_alerts(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    """Alerty wydatków (M39 E1): duży wydatek, podwójne obciążenie, nowa opłata bankowa."""
    minimum = alerts.min_amount(conn)
    return [alert_item(a, minimum) for a in alerts.find(ctx.snap, ctx.today)]


def alert_push_error(conn: sqlite3.Connection, ctx: Context, memo: BalanceMemo) -> list[Item]:
    target = db.kv_get(conn, alerts.PUSH_ERROR_KEY)
    if not target:
        return []
    detail = f"Wysyłka do {target} nieudana — sprawdź opcję alert_notify_service i log add-onu."
    return [Item("alerts_push", "Push o wydatkach nie wychodzi", 1, "/inbox", "error", detail)]


Provider = Callable[[sqlite3.Connection, Context, BalanceMemo], list[Item]]
PROVIDERS: tuple[Provider, ...] = (
    operational,
    uncategorized,
    new_series,
    series_changes,
    renewals,
    card_payments,
    card_due,
    card_limit_check,
    invoice_cards,
    invoice_stale,
    warranty_proposals,
    warranty_ending,
    refund_overdue,
    spend_alerts,
    alert_push_error,
    forecast_low,
    piggy_transfer,
    savings_promo,
    savings_interest_due,
    promo_cards,
    velo_promo_cards,
    rotation_card,
    loan_rate,
    loan_reset,
    wibor_error,
    invest_source_error,
    invest_better_offer,
    invest_maturity,
    vest_soon,
    promo_track_due,
)
SEVERITY_ORDER = {"error": 0, "warn": 1, "info": 2}


def items(
    snap: Snapshot, now: datetime, memo: BalanceMemo, forecast: Forecast | None = None
) -> list[Item]:
    """Wszystkie bieżące karty, także ręcznie ukryte (te odfiltrowuje `visible`)."""
    ctx = Context(now, snap, forecast)
    out = []
    for provider in PROVIDERS:
        with timed(f"p_{provider.__name__}"):
            out.extend(provider(snap.conn, ctx, memo))
    return sorted(out, key=lambda i: SEVERITY_ORDER[i.severity])


def _dismissed(conn: sqlite3.Connection) -> set[str]:
    return set(db.kv_get(conn, DISMISSED_KEY) or [])


def _deleted(conn: sqlite3.Connection) -> set[str]:
    return set(db.kv_get(conn, DELETED_KEY) or [])


def visible(conn: sqlite3.Connection, every: list[Item]) -> list[Item]:
    hidden = _dismissed(conn) | _deleted(conn)
    return [i for i in every if i.key not in hidden]


def not_deleted(conn: sqlite3.Connection, every: list[Item]) -> list[Item]:
    gone = _deleted(conn)
    return [i for i in every if i.key not in gone]


def delete(conn: sqlite3.Connection, key: str) -> None:
    """Usuwa kartę na stałe: klucz (rodzaj + tytuł) zostaje na liście także po zniknięciu karty,
    więc karta o stałym tytule nie wróci, a zmiana tytułu to nowa karta."""
    db.kv_set(conn, DELETED_KEY, sorted(_deleted(conn) | {key}))


def dismiss(conn: sqlite3.Connection, key: str, current: list[Item]) -> None:
    """Ukrywa kartę; z listy wypadają klucze kart, których już nie ma."""
    keep = _dismissed(conn) & {i.key for i in current}
    db.kv_set(conn, DISMISSED_KEY, sorted(keep | {key}))


def restore(conn: sqlite3.Connection) -> None:
    db.kv_set(conn, DISMISSED_KEY, None)
